"""What the providers share: the counter of their calls, and for most their session, their clock and their thread.

A provider needn't inherit any of this: the runner takes whatever matches the protocol (provider.Provider).
"""

import asyncio
import logging
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel

from countdown_providers.api_calls import CallCounter, too_many_requests

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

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
        # The provider's own module's, so what a base class logs is under the same name as the rest.
        self.logger = logging.getLogger(type(self).__module__)
        if session is not None:
            self.calls.watch(session)


class SessionProvider(BaseProvider):
    """A provider that asks its API through the one session it's given."""

    def __init__(self, session: requests.Session, now: Callable[[], datetime] = utc_now) -> None:
        """Ask the API through `session`, counting its calls; `now` stamps fetched_at (a parameter for the tests)."""
        super().__init__(session)
        self.session = session
        self.now = now

    @staticmethod
    def _fetch_each[T](
        ids: Iterable[str], fetch_one: Callable[[str], T | None], log_failure: Callable[[str, Exception], None]
    ) -> dict[str, T]:
        """Return what `fetch_one` gets for each of `ids`, leaving out one it gets None for, or fails for (logged).

        `log_failure` does the logging, as some ids, and some errors' texts, say where a screen is.
        """
        results: dict[str, T] = {}
        for item_id in ids:
            try:
                fetched = fetch_one(item_id)
            except Exception as e:  # noqa: BLE001 -- one bad id mustn't lose the rest of the batch
                log_failure(item_id, e)
                continue
            if fetched is not None:
                results[item_id] = fetched
        return results


class BatchProvider[T: BaseModel](SessionProvider, ABC):
    """A provider that fetches a batch with synchronous calls alone."""

    async def fetch(self, ids: list[str]) -> dict[str, T]:
        """Fetch the data for `ids`, as _fetch_batch does."""
        # One thread for the whole batch, one request after another: a requests session isn't shared across threads.
        return await asyncio.to_thread(self._fetch_batch, ids)

    @abstractmethod
    def _fetch_batch(self, ids: list[str]) -> dict[str, T]:
        """Fetch the data for `ids`, in a worker thread, as provider.Provider's fetch() has it."""


class SingleAnswerProvider[T: BaseModel](SessionProvider, ABC):
    """A provider whose API has one answer for every id, written to one key."""

    async def fetch(self, ids: list[str]) -> dict[str, T]:
        """Fetch the answer if any of `ids` wants it; raises if the API can't be asked.

        Returned under the first of those only: the runner writes a result per id, and every one would go to the same
        key. A failure raises, failing the batch, so the key keeps the last answer until it expires.
        """
        wanting = next(filter(self._wants_answer, ids), None)
        if wanting is None:
            return {}
        return {wanting: await asyncio.to_thread(self._fetch_answer)}

    def _wants_answer(self, item_id: str) -> bool:  # noqa: ARG002 -- for a provider whose answer isn't for every id
        """Whether the answer is for `item_id`."""
        return True

    @abstractmethod
    def _fetch_answer(self) -> T:
        """Fetch the answer, in a worker thread."""
