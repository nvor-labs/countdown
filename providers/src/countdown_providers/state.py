"""How a provider is after a run, as the store contract's ProviderState, which it publishes for Devi (mqtt.py).

It says how the provider is and never what it fetches: no subscribed id, place or URL.
"""

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from countdown_api.models import ProviderState

if TYPE_CHECKING:
    from countdown_providers.provider import Provider
    from countdown_providers.sharding import Shard


def state_after(  # noqa: PLR0913 -- what a run was, each by name
    provider: Provider,
    shard: Shard,
    *,
    subscriptions: int | None,
    ran_at: float,
    ended: float,
    interval_s: float,
    next_run: float,
) -> ProviderState:
    """Return how `provider` is after its run from `ran_at` to `ended`, with the next due at `next_run` (epoch seconds).

    `subscriptions` is how many it fetched for, or None for one that always runs (with fixed_ids).
    """
    api, waiting_until = provider.calls.end_run(
        datetime.fromtimestamp(ended, UTC), datetime.fromtimestamp(next_run, UTC)
    )
    return ProviderState(
        provider=provider.id if shard.count == 1 else f"{provider.id}-{shard.index}",
        source=None if subscriptions is None else provider.name,
        subscriptions=subscriptions,
        ran_at=datetime.fromtimestamp(ran_at, UTC),
        # Never less than 0, should the clock be put back during the run.
        took_s=max(round(ended - ran_at, 3), 0),
        interval_s=interval_s,
        api=api,
        waiting_until=waiting_until,
        calls=provider.calls.counts(),
    )
