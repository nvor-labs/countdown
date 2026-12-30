"""Counts a provider's calls to its API by how each ended, and says from them how the API is after a run.

Each provider has a CallCounter (`calls`, see provider.Provider), which base.BaseProvider makes and has watch the
session the provider asks its API through. A provider that doesn't have that session when it's made has `calls` watch it
later. Only that session: calls to the broker's internal API, to a model or for a picture aren't about the API the
provider is for. Watching changes nothing about a call: it returns or raises what it did.

It's named for what it does, as the store contract's ApiCalls is what it counted (counts()).
"""

from collections import Counter
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Literal

import requests

from countdown_api.models import ApiCalls

if TYPE_CHECKING:
    from collections.abc import Callable

type Outcome = Literal["worked", "throttled", "refused", "server_error", "no_answer"]

# The longest wait taken from a Retry-After, so that no header is too long for a date.
MAX_WAIT_S = 7 * 24 * 60 * 60


def too_many_requests(response: requests.Response) -> bool:
    """Whether the answer is a 429."""
    return response.status_code == HTTPStatus.TOO_MANY_REQUESTS


class CallCounter:
    """One provider's calls to its API since it started, and until when it leaves the API alone."""

    def __init__(
        self,
        is_throttled: Callable[[requests.Response], bool] = too_many_requests,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Count from `now()`. `is_throttled` says whether an answer is the API's way to say "too many"."""
        self.is_throttled = is_throttled
        self.now = now
        self.since = now()
        # Until when the API is left alone, if it asked for that and said until when.
        self.waiting_until: datetime | None = None
        # Whether the API asked for it in this run, and hasn't answered a call since.
        self._asked_to_wait = False
        self._ended: Counter[Outcome] = Counter()
        self._ended_in_run: Counter[Outcome] = Counter()
        # How the API was after the last run that made calls, but for any wait.
        self._api: Literal["ok", "failing"] = "ok"

    def watch(self, session: requests.Session) -> requests.Session:
        """Count every call made through `session` from now on, and return it.

        A call is one request() of the caller's: its redirects, and the retries the session makes by itself, are part
        of it.
        """
        request = session.request

        def counted(*args: Any, **kwargs: Any) -> requests.Response:  # noqa: ANN401 -- whatever request() takes
            try:
                response = request(*args, **kwargs)
            except requests.exceptions.RetryError:
                # The last retry got a 502, 503 or 504 too, which the providers' session raises rather than return.
                self._count("server_error")
                raise
            except requests.RequestException:
                self._count("no_answer")
                raise
            self._count_answer(response)
            return response

        session.request = counted
        return session

    def wait_until(self, until: datetime) -> None:
        """Note that the provider leaves the API alone until `until`, as the API asked for that.

        For a provider with a way of its own to slow down. For any other, a 429 is noted by itself: until its
        Retry-After has passed, or without one until the next run. A call that works ends the wait.
        """
        self.waiting_until = until
        self._asked_to_wait = True

    def counts(self) -> ApiCalls:
        """Return the calls since the start, as the store contract has them."""
        ended = self._ended
        return ApiCalls(
            since=self.since,
            worked=ended["worked"],
            throttled=ended["throttled"],
            refused=ended["refused"],
            server_error=ended["server_error"],
            no_answer=ended["no_answer"],
        )

    def end_run(
        self, ended: datetime, next_run: datetime
    ) -> tuple[Literal["ok", "backing_off", "failing"], datetime | None]:
        """End a run at `ended`, with the next at `next_run`; return how the API is, and until when it's left alone.

        It's the first of these that fits: backing off while it's left alone; as it was, if the run made no calls;
        failing if none of them worked; and otherwise ok.
        """
        in_run, self._ended_in_run = self._ended_in_run, Counter()
        if self._asked_to_wait and (self.waiting_until is None or self.waiting_until <= ended):
            self.waiting_until = next_run
        self._asked_to_wait = False
        if self.waiting_until is not None and self.waiting_until > ended:
            return "backing_off", self.waiting_until
        self.waiting_until = None
        if in_run:
            self._api = "ok" if in_run["worked"] else "failing"
        return self._api, None

    def _count_answer(self, response: requests.Response) -> None:
        if self.is_throttled(response):
            self._throttled(response.headers.get("Retry-After", ""))
        elif response.status_code < HTTPStatus.BAD_REQUEST or response.status_code == HTTPStatus.NOT_FOUND:
            self._count("worked")
            self.waiting_until = None
            self._asked_to_wait = False
        elif response.status_code < HTTPStatus.INTERNAL_SERVER_ERROR:
            self._count("refused")
        else:
            self._count("server_error")

    def _throttled(self, retry_after: str) -> None:
        self._count("throttled")
        self._asked_to_wait = True
        # Seconds only, as the providers that wait by themselves read it. The length is checked as int() refuses a
        # number of thousands of digits.
        seconds = int(retry_after[:10]) if retry_after.isascii() and retry_after.isdigit() else None
        self.waiting_until = None if seconds is None else self.now() + timedelta(seconds=min(seconds, MAX_WAIT_S))

    def _count(self, outcome: Outcome) -> None:
        self._ended[outcome] += 1
        self._ended_in_run[outcome] += 1
