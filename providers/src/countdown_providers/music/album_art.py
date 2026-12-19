"""The album covers the music provider stores beside what's playing, so the renderers never call the image hosts.

Each cover is stored once, however many screens show it, under the store contract's key for its URL
(countdown_api.keys.album_art), as the image file's raw bytes: base64 would take a third more of Redis's 128 MB. The
provider's decoding client can write them because it never reads one back (EXPIRE answers with a number); the
renderers read them with a client that doesn't decode.

Of an album's sizes, the one stored is the smallest at least ART_SIZE tall, else the tallest: countdown_shared's
store.music.art_image picks the same way to find the key, so change both together; the store contract's
music_art.json pins it.

A cover's TTL is renewed each cycle while a player key shows it; one nothing shows lapses by itself. A cover that
can't be fetched is logged and tried again next cycle, and the screen goes without one meanwhile.

Moved here from countdown-server's broker/album_art.py with the music provider. Its logs name a cover's host, never
its URL, which says what someone is listening to.
"""

import logging
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import requests

from countdown_api import keys as store_keys
from countdown_shared.core.log_format import error_reason

if TYPE_CHECKING:
    from collections.abc import Iterable

    import redis

logger = logging.getLogger(__name__)

# The tallest a cover is drawn: the Spotify area is 120 px high in every layout. The renderer scales it down.
ART_SIZE = 120
# Longer than the player key's, so a cover never goes before the key that shows it; short, so one nothing shows is
# soon out of Redis's way. The store contract's.
ART_TTL_S = store_keys.ALBUM_ART_TTL_S
# A 300 px JPEG is about 30 KB (a 640 px one 100 to 200 KB): anything bigger isn't stored, so one odd image can't take
# a large part of Redis's 128 MB.
MAX_ART_BYTES = 256 * 1024
# Each cover is one request; a host that doesn't answer in this long is left alone until the next cycle.
TIMEOUT_S = 5
CHUNK_BYTES = 64 * 1024


def art_key(url: str) -> str:
    """Return the key of the cover at `url`, as its service wrote the URL (the store contract's)."""
    return store_keys.album_art(url)


def art_url(track: object) -> str | None:
    """Return the URL of the cover to store for `track` (a track as the player part holds it); None if it has none.

    None for a local file (no images) and for anything that isn't a track with an album (a podcast episode).
    """
    album = track.get("album") if isinstance(track, dict) else None
    images = album.get("images") if isinstance(album, dict) else None
    sized = [
        (image["height"], image["url"])
        for image in images or ()
        if isinstance(image, dict) and isinstance(image.get("height"), int) and isinstance(image.get("url"), str)
    ]
    if not sized:
        return None
    tall_enough = [image for image in sized if image[0] >= ART_SIZE]
    if tall_enough:
        return min(tall_enough, key=lambda image: image[0])[1]
    return max(sized, key=lambda image: image[0])[1]


def art_urls(queue: dict) -> list[str]:
    """Return the URLs of the covers Spotify's `queue` (the player part) shows: its playing track's, if it has one."""
    url = art_url(queue.get("currently_playing"))
    return [url] if url else []


class AlbumArt:
    """Keeps the covers the player keys show in `store`, fetching each with `session` only when it isn't there."""

    def __init__(self, store: redis.Redis, session: requests.Session | None = None) -> None:
        """Keep covers in `store` (a synchronous client), fetching them with `session` (by default, a new one)."""
        self.store = store
        # The covers come from a couple of hosts, so the session's open connections are reused.
        self.session = session or requests.Session()
        self.fetched = 0
        # This cycle's: covers already seen to (so screens showing the same album cost one call, or one renewal), and
        # hosts that didn't answer (so a host that's down costs one timeout a cycle, not one a cover).
        self._seen: set[str] = set()
        self._down: set[str] = set()

    def new_cycle(self) -> None:
        """Start a cycle: every cover is seen to again (renewed or fetched), and every host tried again."""
        self.fetched = 0
        self._seen.clear()
        self._down.clear()

    def keep(self, urls: Iterable[str]) -> None:
        """Make sure each cover is in the store for another ART_TTL_S: renew the ones there, fetch and write the rest.

        One that can't be fetched is logged and left out. Raises RedisError if Redis can't be written.
        """
        for url in urls:
            if url in self._seen:
                continue
            self._seen.add(url)
            key = art_key(url)
            # EXPIRE answers 0 for a key that's gone (lapsed, or evicted).
            if self.store.expire(key, ART_TTL_S):
                continue
            image = self._fetch(url)
            if image is not None:
                self.store.set(key, image, ex=ART_TTL_S)
                self.fetched += 1

    def _fetch(self, url: str) -> bytes | None:
        """Return the image at `url`, or None (logged) if it isn't an https URL, can't be fetched, or isn't an image."""
        try:
            parts = urlsplit(url)
        except ValueError:
            parts = None
        if parts is None or parts.scheme != "https" or not parts.hostname:
            logger.warning("Music: not fetching a cover: only an https URL is fetched")
            return None
        host = parts.hostname
        if host in self._down:
            return None
        try:
            # Only the host Spotify named is called, never one it redirects to.
            with self.session.get(url, timeout=TIMEOUT_S, stream=True, allow_redirects=False) as response:
                if response.status_code != HTTPStatus.OK:
                    # A redirect too: logged by its status, as a 404 is.
                    raise requests.HTTPError(response=response)
                content_type = response.headers.get("Content-Type", "")
                if not content_type.startswith("image/"):
                    logger.warning("Music: a cover from %s isn't an image (%s); not storing it", host, content_type)
                    return None
                body = bytearray()
                for chunk in response.iter_content(CHUNK_BYTES):
                    body += chunk
                    if len(body) > MAX_ART_BYTES:
                        logger.warning("Music: a cover from %s is over %d bytes; not storing it", host, MAX_ART_BYTES)
                        return None
                return bytes(body)
        except (requests.ConnectionError, requests.Timeout) as e:
            self._down.add(host)
            logger.warning(
                "Music: couldn't reach %s for a cover (%s); trying it again next cycle", host, error_reason(e)
            )
        except requests.RequestException as e:
            logger.warning(
                "Music: couldn't fetch a cover from %s (%s); trying it again next cycle", host, error_reason(e)
            )
        return None
