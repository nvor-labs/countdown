"""NRK's psapi (psapi.nrk.no): the calls the NRK provider makes for a touchscreen's Podcasts tab.

The catalogue's shows and episodes need no login; the owner's favourites and listening progress
(radio/userdata/<sub>/...) take an access token as a bearer, which the broker hands over (countdown-server's
/internal/providers/nrk/owners/<owner>/token). The session's cookies, and their renewal, stay in the broker.

The same calls, and the same errors, as countdown-server's broker/clients/nrk.py, where the broker keeps the rest (the
session's renewal, playback and search).

Nothing here logs, and no error's message holds the token, NRK's id for the person or anything NRK said: only which
step failed and its status. A requests error is raised again `from None`, as its text quotes the URL.
"""

from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import requests

PSAPI_BASE = "https://psapi.nrk.no"
# radio.nrk.no's session is a browser's: it's asked as one.
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
# The psapi version radio.nrk.no asks for.
PSAPI_ACCEPT = "application/json;api-version=3.5"
TIMEOUT = 15


class NrkError(Exception):
    """NRK couldn't be asked, or answered something unexpected. The message never holds anything personal."""


class SessionRefusedError(NrkError):
    """NRK refused the token: it expired, or the person signed out."""


class NotFoundError(NrkError):
    """NRK has no such thing (a 404)."""


def _check(response: requests.Response, step: str) -> requests.Response:
    """Return a 2xx `response`; raise the error its status means otherwise."""
    if response.status_code in {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}:
        msg = f"NRK refused {step} ({response.status_code})"
        raise SessionRefusedError(msg)
    if response.status_code == HTTPStatus.NOT_FOUND:
        msg = f"NRK has nothing for {step}"
        raise NotFoundError(msg)
    if not HTTPStatus.OK <= response.status_code < HTTPStatus.MULTIPLE_CHOICES:
        msg = f"NRK answered {step} with {response.status_code}"
        raise NrkError(msg)
    return response


def _json(response: requests.Response, step: str) -> Any:  # noqa: ANN401 -- NRK's JSON
    try:
        return response.json()
    except ValueError:
        msg = f"NRK's answer to {step} wasn't JSON"
        raise NrkError(msg) from None


def _psapi(
    path: str,
    step: str,
    *,
    token: str | None = None,
    params: dict[str, Any] | None = None,
    session: requests.Session | None = None,
) -> requests.Response:
    """GET a psapi path, with `token` as the bearer if given; raise NrkError (or a subclass) unless it answers 2xx.

    Through `session` if given, so its connections are reused.
    """
    headers = {"Accept": PSAPI_ACCEPT, "User-Agent": USER_AGENT}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = (session or requests).get(f"{PSAPI_BASE}{path}", params=params, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as error:
        # The error's type only: its text quotes the URL, which has NRK's id for the person.
        msg = f"Couldn't reach NRK for {step} ({type(error).__name__})"
        raise NrkError(msg) from None
    return _check(response, step)


def _segment(value: str) -> str:
    """Return a path segment, escaped: ids come from NRK and the device, and never make a path of their own."""
    return quote(value, safe="")


def favourites(token: str, user_id: str, *, session: requests.Session | None = None) -> Any:  # noqa: ANN401 -- NRK's JSON
    """Return the person's favourites as NRK answers them (radio.nrk.no's "Mitt innhold"), those they marked."""
    path = f"/radio/userdata/{_segment(user_id)}/favourites"
    params = {"favouriteType": "manual", "sortOrder": "descending", "pageSize": 50}
    return _json(_psapi(path, "the favourites", token=token, params=params, session=session), "the favourites")


def podcast(podcast_id: str, *, session: requests.Session | None = None) -> dict[str, Any]:
    """Return the catalogue's show (radio/catalog/podcast/<id>). NotFoundError for none."""
    answer = _json(_psapi(f"/radio/catalog/podcast/{_segment(podcast_id)}", "a show", session=session), "a show")
    return answer if isinstance(answer, dict) else {}


def episodes(podcast_id: str, page_size: int, *, session: requests.Session | None = None) -> dict[str, Any]:
    """Return the show's newest `page_size` episodes, newest first, as the catalogue answers them."""
    path = f"/radio/catalog/podcast/{_segment(podcast_id)}/episodes"
    params = {"pageSize": page_size, "sort": "desc"}
    answer = _json(_psapi(path, "a show's episodes", params=params, session=session), "episodes")
    return answer if isinstance(answer, dict) else {}


def progresses(token: str, user_id: str, href: str, *, session: requests.Session | None = None) -> Any:  # noqa: ANN401 -- NRK's JSON
    """Return the person's progress on a page of episodes: the `progresses` link that page has, for their id."""
    path = href.replace("{userId}", _segment(user_id))
    if not path.startswith("/radio/userdata/"):
        msg = "a progresses link that isn't the person's userdata"
        raise NrkError(msg)
    return _json(_psapi(path, "the progresses", token=token, session=session), "the progresses")
