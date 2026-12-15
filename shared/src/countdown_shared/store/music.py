"""What the music provider (countdown_providers.music) stores for the Spotify area, and the renderer reads back.

The provider stores Spotify's answers as they came, so the contract is the JSON itself: Spotify's part is in its own
shapes (/me/player/queue, /me/top/tracks, ...), read with the models in countdown_shared.spotify.models. Only these
wrappers are the store's own. The store contract (countdown-api's store.yaml: StoredPlayer, StoredTop) pins them, and
its music_player.json and music_top.json (countdown_api.fixtures) are an example of each, which the provider's and the
renderer's tests both read, so neither side can drift alone.

A part is None when the provider couldn't fetch it; nothing playing is a Queue with no currently_playing, not None. A
part the models don't list (one an older provider wrote) is ignored.

The playing track's cover isn't in the JSON: the provider stores the image itself, under keys.album_art(its URL), and
picks which of the album's sizes the same way as art_image. The contract's music_art.json is the keys it stores for
music_player.json (each holding music_art.jpg's bytes in the tests).
"""

from pydantic import BaseModel

from countdown_shared.spotify.models import Album, Artist, Image, Playback, Queue, TopResponse, Track
from countdown_shared.store.models import Stored

# The tallest a cover is drawn: the Spotify area is 120 px high in every layout (rendering/layouts). The renderer
# scales the stored one down to the style's size; a smaller one would stay small, as thumbnail() never scales up.
ART_SIZE = 120


def art_image(album: Album) -> Image | None:
    """Return which of the album's sizes of cover is the one in the store; None if it has none (a local file).

    The smallest at least ART_SIZE tall, else the tallest: Spotify's 300 px of its 640, 300 and 64. The music provider
    (countdown_providers.music.album_art) picks the same way, so change both together.
    """
    if not album.images:
        return None
    tall_enough = [image for image in album.images if image.height >= ART_SIZE]
    if tall_enough:
        return min(tall_enough, key=lambda image: image.height)
    return max(album.images, key=lambda image: image.height)


class StoredPlayer(Stored):
    """What Spotify is playing, and what's up next: the value of `v1:spotify:<device id>` (TTL ~3 min).

    `spotify` is its /me/player/queue. `spotify_playback` is how far into the track it was
    (/me/player/currently-playing): fetched more often than the queue, so with a time of its own, and absent from a key
    written before it existed or when nothing plays.
    """

    spotify: Queue | None = None
    spotify_playback: Playback | None = None


class TopLists(BaseModel):
    """The top five tracks and artists over one time range, as Spotify's /me/top/tracks and /me/top/artists answer."""

    tracks: TopResponse[Track]
    artists: TopResponse[Artist]


class StoredTop(Stored):
    """Spotify's top lists by its time range: the value of `v1:spotify-top:<device id>` (TTL ~2 h).

    Keyed "long_term" and "short_term", the ranges the Spotify area's top pages show.
    """

    spotify: dict[str, TopLists] | None = None
