"""What the providers of a device's own data share: the broker says which devices to fetch, and with what."""

import asyncio
import time
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from countdown_providers.api_calls import too_many_requests
from countdown_providers.base import BaseProvider
from countdown_shared.store import keys

if TYPE_CHECKING:
    from collections.abc import Callable

    import redis
    import requests
    from pydantic import BaseModel

    from countdown_providers.broker import InternalClient

# How often a bursting provider runs, and the pace it asks of the screens it bursts for, in seconds: the fastest the
# broker allows (countdown-server's services/pace.py's HINT_FLOOR_S).
BURST_INTERVAL_S = 20
PACE_S = 20


class BrokerProvider(BaseProvider):
    """A provider that asks the broker's internal API which devices to fetch."""

    # More than a shard will ever have: every subscribed device is one batch, so the broker is asked once a cycle.
    batch_size = 1_000_000

    def __init__(
        self,
        client: InternalClient,
        session: requests.Session | None = None,
        *,
        is_throttled: Callable[[requests.Response], bool] = too_many_requests,
    ) -> None:
        """Ask the broker through `client` (this provider's own: its session isn't shared); the rest as BaseProvider."""
        super().__init__(session, is_throttled=is_throttled)
        self.client = client


class DeviceProvider(BrokerProvider, ABC):
    """A provider that writes each device's keys itself, as it's fetched, rather than leave them to the runner."""

    def __init__(
        self,
        client: InternalClient,
        store: redis.Redis,
        clock: Callable[[], float] = time.time,
        *,
        is_throttled: Callable[[requests.Response], bool] = too_many_requests,
    ) -> None:
        """Ask the broker through `client`, and read and write the store through `store`, a synchronous client.

        `store` decodes (decode_responses=True). `clock` gives the time in epoch seconds (a parameter for the tests).
        """
        super().__init__(client, is_throttled=is_throttled)
        self.store = store
        self.clock = clock
        # What the last fetch()'s run_cycle returned.
        self.written = 0

    async def fetch(self, ids: list[str]) -> dict[str, BaseModel]:
        """Fetch and write the devices among `ids` that the broker lists; return nothing for the runner to write."""
        self.written = await asyncio.to_thread(self.run_cycle, ids)
        return {}

    @abstractmethod
    def run_cycle(self, ids: list[str]) -> int:
        """Fetch and write the devices, in a worker thread; return how many keys were written.

        Raises RedisError if the store can't be written, which fails the cycle (the runner logs it).
        """


class BurstProvider(DeviceProvider, ABC):
    """A device provider that runs faster, and has the screen follow, while a device is active.

    Its run_cycle sets `_cycled_at`, and drops from `_active` the devices no longer wanted.
    """

    # Its subscription source, which its pace keys are under.
    name: str
    # How often a cycle runs while no device is active, in seconds.
    idle_interval_s: float

    def __init__(
        self,
        client: InternalClient,
        store: redis.Redis,
        clock: Callable[[], float] = time.time,
        *,
        is_throttled: Callable[[requests.Response], bool] = too_many_requests,
    ) -> None:
        """Take what DeviceProvider does."""
        super().__init__(client, store, clock, is_throttled=is_throttled)
        # The devices active when last fetched. One whose fetch fails stays as it was, so a hiccup doesn't slow the
        # screen in the middle of a burst.
        self._active: set[str] = set()
        # When the last cycle ran: the runner doesn't run one while nothing is subscribed, so a burst left from before
        # then would never end.
        self._cycled_at = float("-inf")

    @property
    def interval_s(self) -> float:
        """Return BURST_INTERVAL_S while any device is active, else idle_interval_s. The runner asks each wait."""
        bursting = self._active and self.clock() - self._cycled_at < self.idle_interval_s
        return BURST_INTERVAL_S if bursting else self.idle_interval_s

    def _set_active(self, device_id: str, *, active: bool) -> bool:
        """Record whether the device is active; return whether its screen is due a render: if it is, or just stopped.

        One last render takes what ended off the screen.
        """
        due = active or device_id in self._active
        (self._active.add if active else self._active.discard)(device_id)
        return due

    def _write_pace(self, pipe: redis.client.Pipeline, device_id: str, *, active: bool) -> None:
        """Queue the device's pace key: set while it's active, else deleted.

        It lapses unless the next cycle renews it: three burst cycles, so one missed fetch doesn't slow the screen.
        """
        key = keys.pace(self.name, device_id)
        if active:
            pipe.set(key, PACE_S, ex=keys.PACE_TTL_S)
        else:
            pipe.delete(key)
