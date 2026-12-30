"""An OAuth access token for the broker's internal API, got from Pocket ID with the pod's own ServiceAccount token.

The pod holds no secret for this. The cluster mounts a ServiceAccount token made out to Pocket ID in it
(OAUTH_SA_TOKEN_PATH, a projected volume, which the kubelet renews), and Pocket ID trusts the cluster's key for the
pod's client there: federated client credentials. FederatedTokenProvider sends that token as the client's assertion in
a client_credentials request to Pocket ID's token endpoint (OAUTH_TOKEN_URL), asking for the broker's internal API as
the audience (OAUTH_AUDIENCE), and gets a short-lived access token back, which broker.InternalClient sends as its
bearer token. config.Settings.broker() makes one when OAUTH_TOKEN_URL and OAUTH_CLIENT_ID are set.

It's synchronous (requests), like the client it serves. The access token is kept until a minute before it expires,
under a lock, so threads that share a token provider make one request between them.

Every failure is one exception, TokenError. Neither its message nor anything else here ever has the ServiceAccount
token, the access token or what Pocket ID answered: only what failed, an error's type and the status. Each error it
stands for is dropped (`from None`), so not even a traceback logged with it quotes one of them. Nothing here logs.
"""

import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING

import requests

if TYPE_CHECKING:
    from collections.abc import Callable

# Where the cluster mounts the pod's ServiceAccount token for Pocket ID, unless OAUTH_SA_TOKEN_PATH says otherwise.
DEFAULT_SA_TOKEN_PATH = "/var/run/secrets/tokens/pocket-id"  # noqa: S105 -- a path, not a token
# (connect, read), in seconds.
TIMEOUT_S = (3, 10)
# How long before an access token expires a new one is fetched, in seconds.
RENEW_EARLY_S = 60
# Says the client assertion is a JWT (RFC 7523).
CLIENT_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"


class TokenError(Exception):
    """Pocket ID gave no access token. The message says why, and is safe to log."""


class FederatedTokenProvider:
    """Gets the pod an access token from Pocket ID with its ServiceAccount token: get_token() and invalidate()."""

    def __init__(  # noqa: PLR0913 -- the four settings, and two for the tests, by name
        self,
        token_url: str,
        client_id: str,
        audience: str | None = None,
        sa_token_path: str = DEFAULT_SA_TOKEN_PATH,
        *,
        session: requests.Session | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Make the token provider. Nothing is read or sent until get_token().

        `audience` is the API the token is for (the request's `resource`); without one Pocket ID makes the token out
        to the client itself. Usually made by config.Settings.broker(). `session` and `monotonic` are for the tests.
        """
        self._token_url = token_url
        self._client_id = client_id
        self._audience = audience or ""
        self._sa_token_path = Path(sa_token_path)
        self._session = session or requests.Session()
        self._monotonic = monotonic
        # Held for a whole request to Pocket ID, so the session is only ever used by one thread at a time.
        self._lock = threading.Lock()
        self._access_token: str | None = None
        # When to fetch the next one, by the monotonic clock: RENEW_EARLY_S before the kept one expires.
        self._renew_at = 0.0

    def get_token(self) -> str:
        """Return an access token: the kept one, or a new one from Pocket ID once that is about to expire.

        Raises TokenError if Pocket ID gives none. A failure isn't remembered: the next call asks again.
        """
        with self._lock:
            if self._access_token is not None and self._monotonic() < self._renew_at:
                return self._access_token
            # Read before asking, so the token is never thought to last longer than it does.
            asked_at = self._monotonic()
            access_token, expires_in = self._exchange()
            self._access_token = access_token
            self._renew_at = asked_at + expires_in - RENEW_EARLY_S
            return access_token

    def invalidate(self) -> None:
        """Forget the kept access token, so the next get_token() asks Pocket ID. For when the broker refuses it."""
        with self._lock:
            self._access_token = None

    def _exchange(self) -> tuple[str, float]:
        """Ask Pocket ID for an access token; return it and the seconds it lasts (0 if the answer doesn't say)."""
        form = {
            "grant_type": "client_credentials",
            "client_id": self._client_id,
            "client_assertion_type": CLIENT_ASSERTION_TYPE,
            "client_assertion": self._read_sa_token(),
        }
        if self._audience:
            form["resource"] = self._audience
        try:
            response = self._send(form)
        except requests.RequestException as e:
            # Its text has the URL.
            msg = f"OAuth token: the request failed ({type(e).__name__})"
            raise TokenError(msg) from None
        if response.status_code != HTTPStatus.OK:
            msg = f"OAuth token: Pocket ID answered {response.status_code}"
            raise TokenError(msg)
        try:
            body = response.json()
        except ValueError:
            body = None
        answer = body if isinstance(body, dict) else {}
        access_token = answer.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            msg = "OAuth token: Pocket ID answered 200 without an access token"
            raise TokenError(msg)
        expires_in = answer.get("expires_in")
        # One that doesn't say how long it lasts is used for this call and not kept.
        return access_token, expires_in if isinstance(expires_in, (int, float)) else 0

    def _send(self, form: dict[str, str]) -> requests.Response:
        """Post the form to Pocket ID, and once more if the connection fails.

        A timeout isn't tried again: the threads that wait for the token would wait for as long once more.
        """
        try:
            return self._post(form)
        except requests.Timeout:
            raise
        except requests.ConnectionError:
            pass
        return self._post(form)

    def _post(self, form: dict[str, str]) -> requests.Response:
        return self._session.post(
            self._token_url,
            data=form,
            timeout=TIMEOUT_S,
            # The ServiceAccount token would go with it; the token endpoint never redirects.
            allow_redirects=False,
        )

    def _read_sa_token(self) -> str:
        """Read the ServiceAccount token as it is now: the kubelet replaces the file before the token in it expires."""
        try:
            sa_token = self._sa_token_path.read_text(encoding="utf-8").strip()
        except (OSError, ValueError) as e:
            msg = f"OAuth token: couldn't read the ServiceAccount token ({type(e).__name__})"
            raise TokenError(msg) from None
        if not sa_token:
            msg = "OAuth token: the ServiceAccount token is empty"
            raise TokenError(msg)
        return sa_token
