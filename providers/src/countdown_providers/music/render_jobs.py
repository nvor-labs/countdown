"""Asking the render pool to draw a screen now, while its music plays, rather than at the next minute's tick.

The queue is countdown_shared's (store.render_queue: the store contract's enqueue script, which the render pool and the
broker run too), so a screen is in the queue at most once however many ask. Only the screens the pool renders are
queued, those in `v1:render:screens`: the pool's worker would drop a job for any other, and with no pool running nothing
would take jobs off the list, which has no TTL. As countdown-server's broker/services/render_jobs.py did for the music
provider there.

A job is only ever a hint: a Redis that can't be asked is logged by the error's type (never a failed command's text,
which quotes its keys and values) and not raised, and the next minute's tick draws the screen anyway.
"""

import logging
from typing import TYPE_CHECKING

from redis import RedisError

from countdown_shared.core.log_format import error_reason
from countdown_shared.store import keys, render_queue

if TYPE_CHECKING:
    from collections.abc import Iterable

    from redis import Redis

logger = logging.getLogger(__name__)


def enqueue(client: Redis, device_ids: Iterable[str]) -> int:
    """Queue a render of each screen the pool renders and that isn't queued already; return how many this queued.

    Two round trips: which of them the pool renders, then the jobs. A Redis that can't be asked is logged (its error's
    type) and counts as none queued: never raised.
    """
    device_ids = list(device_ids)
    if not device_ids:
        return 0
    try:
        slugs = client.hmget(keys.RENDER_SCREENS, device_ids)
        pooled = [device_id for device_id, slug in zip(device_ids, slugs, strict=True) if slug]
        if not pooled:
            return 0
        return render_queue.enqueue_all(client, pooled)
    except RedisError as error:
        logger.warning(
            "Couldn't queue %d render jobs (%s); the next tick draws them", len(device_ids), error_reason(error)
        )
        return 0
