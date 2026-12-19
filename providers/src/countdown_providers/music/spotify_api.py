"""Spotify's Web API, called with an access token and nothing else: no app, no database, no refresh token.

The music provider (music/main.py) calls it with the token the broker hands it; the refresh token, and the refreshing,
are the broker's alone. The same calls as countdown-server's broker/clients/spotify_api.py.
"""

from http import HTTPStatus
from typing import Any

import requests

API_URL = "https://api.spotify.com/v1"
# One connection pool for every call: the provider asks Spotify several times a cycle, a cycle at a time.
SESSION = requests.Session()


def get_queue(access_token: str) -> dict[str, Any]:
    """Return Spotify's /me/player/queue: what's playing and what's up next, with `currently_playing` and `queue`.

    {} when nothing is playing (204). Raises requests.HTTPError for an error answer: a 401 when Spotify refused the
    token, a 429 when it's rate-limiting the app.
    """
    return _get("/me/player/queue", access_token)


def get_currently_playing(access_token: str) -> dict[str, Any]:
    """Return Spotify's /me/player/currently-playing: the track, `progress_ms` and `is_playing`.

    {} when nothing is playing (204). Much cheaper than the queue, so the music provider asks it every few seconds
    while something plays. Raises requests.HTTPError for an error answer.
    """
    return _get("/me/player/currently-playing", access_token)


def get_users_top_items(access_token: str, type_: str, params: dict[str, str]) -> dict[str, Any]:
    """Return Spotify's top artists or tracks (`type_`), as its paging object (`items`, `total`, ...).

    {} for a 204. Raises requests.HTTPError for an error answer.
    """
    return _get(f"/me/top/{type_}", access_token, params)


def _get(path: str, access_token: str, params: dict[str, str] | None = None) -> dict[str, Any]:
    """GET a Web API path with `access_token` and return its JSON; {} for an empty answer (204).

    Raises requests.HTTPError for an error answer, with a body or without.
    """
    response = SESSION.get(
        f"{API_URL}{path}",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=10,
        params=params,
    )
    if response.status_code == HTTPStatus.NO_CONTENT:
        return {}
    response.raise_for_status()
    if not response.content:
        return {}
    return response.json()
