"""What the providers share: the counter of their calls, and for most their session, their clock and their thread.

A provider needn't inherit any of this: the runner takes whatever matches the protocol (provider.Provider).
"""

import asyncio
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel

from countdown_providers.api_calls import CallCounter, too_many_requests

if TYPE_CHECKING:
    from collections.abc import Callable

    import requests


def utc_now() -> datetime:
    """Return the time now, in UTC."""
    return datetime.now(UTC)


class BaseProvider:
    """A provider with a counter of its calls to its API."""

    def __init__(
        self,
        session: requests.Session | None = None,
        *,
        is_throttled: Callable[[requests.Response], bool] = too_many_requests,
    ) -> None:
        """Count the calls made through `session`; one that isn't known yet is for `calls.watch` once it is.

        Watch a session once only, or its calls count twice. `is_throttled` is the CallCounter's.
        """
        self.calls = CallCounter(is_throttled)
        if session is not None:
            self.calls.watch(session)


class SessionProvider(BaseProvider):
    """A provider that asks its API through the one session it's given."""

    def __init__(self, session: requests.Session, now: Callable[[], datetime] = utc_now) -> None:
        """Ask the API through `session`, counting its calls; `now` stamps fetched_at (a parameter for the tests)."""
        super().__init__(session)
        self.session = session
        self.now = now


class BatchProvider[T: BaseModel](SessionProvider, ABC):
    """A provider that fetches a batch with synchronous calls alone."""

    async def fetch(self, ids: list[str]) -> dict[str, T]:
        """Fetch the data for `ids`, as _fetch_batch does."""
        # One thread for the whole batch, one request after another: a requests session isn't shared across threads.
        return await asyncio.to_thread(self._fetch_batch, ids)

    @abstractmethod
    def _fetch_batch(self, ids: list[str]) -> dict[str, T]:
        """Fetch the data for `ids`, in a worker thread, as provider.Provider's fetch() has it."""
