"""Apple Music's web API, called with the two tokens and nothing else, and its songs in Spotify's shapes.

No MusicKit key: the music provider (music/main.py) calls it with the developer token the broker signed and the
listener's user token, which the broker hands it. The tokens and the log of plays are the broker's alone. The same
calls as countdown-server's broker/clients/apple_music_api.py.
"""

from http import HTTPStatus

import requests

API_URL = "https://api.music.apple.com/v1"
# How many pages of recently played tracks are read on each call: Apple hands them over ten to a page.
RECENT_PAGES = 2
# The cover size asked for; the renderer scales it down to its own.
ARTWORK_SIZE = 300


class AppleMusicRefusedError(Exception):
    """Apple refused the listener's token: it expired or was revoked, so they have to connect again."""


def recently_played(user_token: str, developer: str) -> list[dict]:
    """Return the listener's recently played songs, newest first, as Apple's song resources.

    `developer` is the developer token to call with, which the broker signed (the MusicKit key never leaves it). Raises
    AppleMusicRefusedError when Apple refuses the user token, and requests' errors when Apple can't be asked.
    """
    headers = {"Authorization": f"Bearer {developer}", "Music-User-Token": user_token}
    songs: list[dict] = []
    path: str | None = "/me/recent/played/tracks"
    for _ in range(RECENT_PAGES):
        if path is None:
            break
        response = requests.get(f"{API_URL}{path.removeprefix('/v1')}", headers=headers, timeout=10)
        if response.status_code in {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}:
            raise AppleMusicRefusedError
        response.raise_for_status()
        body = response.json()
        songs += [item for item in body.get("data", []) if item.get("type") in {"songs", "library-songs"}]
        path = body.get("next")
    return songs


def as_track(song: dict) -> dict:
    """Return Apple's song resource in the shape of a Spotify track, as far as the renderer reads one."""
    attributes = song.get("attributes", {})
    artwork = attributes.get("artwork")
    images = []
    if artwork and artwork.get("url"):
        url = artwork["url"].replace("{w}", str(ARTWORK_SIZE)).replace("{h}", str(ARTWORK_SIZE))
        images.append({"width": ARTWORK_SIZE, "height": ARTWORK_SIZE, "url": url})
    return {
        "name": attributes.get("name", ""),
        "duration_ms": attributes.get("durationInMillis", 0),
        "artists": [{"name": attributes.get("artistName", "")}],
        "album": {"name": attributes.get("albumName", ""), "images": images},
    }
