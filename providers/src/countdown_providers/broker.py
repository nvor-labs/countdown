"""The providers' client for the broker's internal API (countdown-server's /internal/providers/*).

The providers that need what only the broker has (a device's Spotify token, a household's Glow accounts, the parcels to
track) ask it over HTTP. The broker serves only /internal/* on its port 5001, where the cluster points
BROKER_INTERNAL_URL (config.Settings). The same client as countdown-server's broker/providers/internal_client.py, so a
provider moved here from there keeps its calls: InternalClient and InternalApiError, with the same methods.

A call carries one of two bearer tokens:

- An OAuth access token from Pocket ID, when the client has a token provider (oauth.FederatedTokenProvider, which
  config.Settings.broker() makes when OAUTH_TOKEN_URL and OAUTH_CLIENT_ID are set). If the broker answers 401, the
  token is dropped, a new one fetched and the call sent once more.
- The token both share, INTERNAL_API_TOKEN (the Secret `internal`, from OpenBao), when it has none. Until the broker
  takes OAuth tokens alone it is the fallback too: when Pocket ID gives no token, or the broker answers 401 to a new
  one as well, that call is made with INTERNAL_API_TOKEN if it is set, and a warning says so (the same one at most
  every FALLBACK_WARNING_S). So the OAuth settings can arrive before the broker takes tokens, and going back needs
  no deploy.

It's synchronous (requests), like every provider's HTTP calls: call it from the provider's worker thread
(asyncio.to_thread), never on the event loop, and give each provider its own client, as a requests.Session isn't shared
across threads.

Every failure is one exception, InternalApiError, which a provider catches to leave an id out or lets the runner log
for the batch. Neither its message nor the logs here ever have the URL (a path can name a device or an owner), a
token or what the broker answered: only the method and the status, and why Pocket ID gave no token (oauth.TokenError's
text, as safe). Each requests error is re-raised `from None`, so not even a traceback logged with it quotes the URL.
error_reason() of it is its type alone; its own text is safe to log, and says the method and the status.

A GET is tried again a few times on a 502, 503 or 504 (the broker restarting behind a deploy, or its internal API off)
or when the broker can't be reached. A POST or DELETE is tried once: it may have happened, and a second could renew a
token twice. A 401 is the one answer any of them is sent again after, with another token: the broker refused the call
before doing anything.
"""

import logging
import time
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import requests

from countdown_providers.oauth import TokenError

if TYPE_CHECKING:
    from collections.abc import Callable

    from countdown_providers.oauth import FederatedTokenProvider

# The internal API of a broker on this machine, for development: the cluster sets BROKER_INTERNAL_URL.
DEFAULT_URL = "http://127.0.0.1:5001"
# (connect, read), in seconds.
TIMEOUT_S = (3, 10)
# How many times a GET is tried in all, and how long to wait before the second (doubled before each after it).
GET_ATTEMPTS = 3
RETRY_BACKOFF_S = 0.5
RETRY_STATUSES = frozenset({HTTPStatus.BAD_GATEWAY, HTTPStatus.SERVICE_UNAVAILABLE, HTTPStatus.GATEWAY_TIMEOUT})
# Seconds before the warning that calls go with INTERNAL_API_TOKEN is repeated for the same reason: some providers
# call every 20 s.
FALLBACK_WARNING_S = 300

logger = logging.getLogger(__name__)


class InternalApiError(Exception):
    """A call to the internal API failed.

    `status` is the HTTP status (None if there was no answer), and `error` the `error` code of the answer's JSON body
    if it had one (`not_linked`, say), for the caller to tell failures apart. Neither the URL nor the body is in the
    message.
    """

    def __init__(self, message: str, status: int | None = None, error: str | None = None) -> None:
        """See the class."""
        super().__init__(message)
        self.status = status
        self.error = error


class InternalClient:
    """Calls the broker's internal API: get_json, post_json and delete, each with a path under it (/internal/...)."""

    def __init__(  # noqa: PLR0913 -- the broker, its two kinds of token, and three for the tests
        self,
        base_url: str,
        token: str | None,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        *,
        token_provider: FederatedTokenProvider | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Make the client. Nothing is sent until a call, and a call with no token fails before sending anything.

        `token` is INTERNAL_API_TOKEN, and `token_provider` gets OAuth tokens from Pocket ID. With both, a call goes
        with an OAuth token, and with `token` only when that can't be had or the broker refuses it (see the module).
        Usually made by config.Settings.broker(). `session`, `sleep` and `monotonic` are for the tests.
        """
        self.base_url = base_url.rstrip("/")
        self._token = token or ""
        self._token_provider = token_provider
        # A plain session: the retries are this class's, and only a GET's (countdown_shared's retrying_session
        # would try a POST again too).
        self._session = session or requests.Session()
        self._sleep = sleep
        self._monotonic = monotonic
        # When each reason for falling back to INTERNAL_API_TOKEN was last warned of, by the monotonic clock.
        self._fallback_warned_at: dict[str, float] = {}

    @property
    def has_token(self) -> bool:
        """Return whether there's a token to call with, or a token provider to get one from.

        A provider's main() can check it to warn at start.
        """
        return bool(self._token) or self._token_provider is not None

    def get_json(self, path: str) -> dict[str, Any]:
        """GET `path` and return its JSON object, trying again on a gateway error or no connection."""
        for attempt in range(1, GET_ATTEMPTS + 1):
            last = attempt == GET_ATTEMPTS
            try:
                response = self._send("GET", path)
            except requests.ConnectionError as e:
                if last:
                    error = _unreachable("GET", e)
                    raise error from None
                logger.warning("Internal API: GET couldn't connect (%s); trying again", type(e).__name__)
            else:
                if last or response.status_code not in RETRY_STATUSES:
                    return _json_object("GET", response)
                logger.warning("Internal API: GET answered %s; trying again", response.status_code)
            self._sleep(RETRY_BACKOFF_S * 2 ** (attempt - 1))
        raise AssertionError  # unreachable: the last attempt returns or raises

    def post_json(self, path: str, body: Any) -> dict[str, Any]:  # noqa: ANN401 -- any JSON value
        """POST `body` as JSON to `path`, once, and return its JSON object."""
        try:
            response = self._send("POST", path, json=body)
        except requests.ConnectionError as e:
            error = _unreachable("POST", e)
            raise error from None
        return _json_object("POST", response)

    def delete(self, path: str) -> None:
        """DELETE `path`, once."""
        try:
            response = self._send("DELETE", path)
        except requests.ConnectionError as e:
            error = _unreachable("DELETE", e)
            raise error from None
        _check("DELETE", response)

    def _send(self, method: str, path: str, json: Any = None) -> requests.Response:  # noqa: ANN401 -- any JSON value
        """Send the request; raise InternalApiError for anything but a connection error, which the caller handles."""
        if not path.startswith("/"):
            msg = "the path must be absolute: /internal/..."
            raise ValueError(msg)
        if self._token_provider is not None:
            return self._send_with_oauth(self._token_provider, method, path, json)
        if not self._token:
            msg = f"Internal API: no {method}, as INTERNAL_API_TOKEN isn't set"
            raise InternalApiError(msg)
        return self._request(method, path, json, self._token)

    def _send_with_oauth(
        self,
        token_provider: FederatedTokenProvider,
        method: str,
        path: str,
        json: Any,  # noqa: ANN401 -- any JSON value
    ) -> requests.Response:
        """Send the request with an OAuth token, and return the broker's answer to it.

        A 401 gets it sent once more, with a new token. If Pocket ID gives no token, or the second answer is a 401
        too, the request goes with INTERNAL_API_TOKEN instead when that is set. When it isn't, the second 401 is the
        answer, and Pocket ID giving no token is an InternalApiError.
        """
        try:
            response = self._request(method, path, json, token_provider.get_token())
            if response.status_code == HTTPStatus.UNAUTHORIZED:
                # The token was the kept one, which the broker may have stopped taking. The broker refused the call
                # before doing anything, so even a POST is safe to send again.
                logger.debug("Internal API: %s answered 401; trying again with a new OAuth token", method)
                token_provider.invalidate()
                response = self._request(method, path, json, token_provider.get_token())
        except TokenError as e:
            if not self._token:
                msg = f"Internal API: no {method}, as Pocket ID gave no token and INTERNAL_API_TOKEN isn't set ({e})"
                raise InternalApiError(msg) from None
            reason = f"Pocket ID gave no token ({e})"
        else:
            if response.status_code != HTTPStatus.UNAUTHORIZED or not self._token:
                return response
            reason = "the broker answered 401 to a new OAuth token"
        self._warn_of_fallback(reason)
        return self._request(method, path, json, self._token)

    def _warn_of_fallback(self, reason: str) -> None:
        """Warn that a call goes with INTERNAL_API_TOKEN, at most every FALLBACK_WARNING_S for the same reason.

        `reason` is safe to log: the broker's status, or oauth.TokenError's text.
        """
        now = self._monotonic()
        warned_at = self._fallback_warned_at.get(reason)
        if warned_at is not None and now - warned_at < FALLBACK_WARNING_S:
            return
        self._fallback_warned_at[reason] = now
        logger.warning("Internal API: calling with INTERNAL_API_TOKEN, as %s", reason)

    def _request(self, method: str, path: str, json: Any, token: str) -> requests.Response:  # noqa: ANN401 -- any JSON value
        """Send the request once with `token`; raise InternalApiError for anything but a connection error."""
        try:
            return self._session.request(
                method,
                self.base_url + path,
                json=json,
                headers={"Authorization": f"Bearer {token}"},
                timeout=TIMEOUT_S,
                # The token would go with it; the internal API never redirects.
                allow_redirects=False,
            )
        except requests.ConnectionError:
            raise
        except requests.RequestException as e:
            # A read timeout, say. Its text has the URL.
            msg = f"Internal API: {method} failed ({type(e).__name__})"
            raise InternalApiError(msg) from None


def _unreachable(method: str, error: requests.ConnectionError) -> InternalApiError:
    # The exception's text has the URL.
    return InternalApiError(f"Internal API: {method} couldn't connect ({type(error).__name__})")


def _check(method: str, response: requests.Response) -> None:
    """Raise InternalApiError unless the answer is a 2xx."""
    if HTTPStatus.OK <= response.status_code < HTTPStatus.MULTIPLE_CHOICES:
        return
    try:
        body = response.json()
    except ValueError:
        body = None
    error = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), str) else None
    msg = f"Internal API: {method} answered {response.status_code}"
    raise InternalApiError(msg, status=response.status_code, error=error)


def _json_object(method: str, response: requests.Response) -> dict[str, Any]:
    """Return the 2xx answer's JSON object; raise InternalApiError for any other answer."""
    _check(method, response)
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        msg = f"Internal API: {method} answered {response.status_code} without a JSON object"
        raise InternalApiError(msg, status=response.status_code)
    return body
