"""Asking the render pool to draw a screen now, rather than at the next minute's tick, after its data changed.

The developer provider queues one on each cycle of a release, and the parcel provider when a screen's parcels change
status: always after writing the data, so the render reads the new data. Moved here from countdown-server's
broker/services/render_jobs.py with those providers, so they queue exactly what they did there.

`enqueue` runs the store contract's enqueue script (countdown_api.scripts.ENQUEUE, which the pool's own
countdown_shared.store.render_queue runs too): `SET v1:render:queued:<id> NX` with RENDER_QUEUED_TTL_MS, and only if
that set it, `LPUSH v1:render:jobs <id>`. So a screen is in the queue at most once however many ask.

Unlike render_queue.enqueue_all, only the screens the pool renders are queued: those in `v1:render:screens`, read first.
The pool's worker would drop a job for any other, and with no pool running nothing would take jobs off the list, which
has no TTL; so a screen the pool doesn't draw gets nothing written.

A job is only ever a hint: a Redis that can't be asked is logged by the error's type (never a failed command's text,
which quotes its keys and values) and not raised, and the next minute's tick draws the screen anyway.
"""

import logging
from typing import TYPE_CHECKING

from redis import RedisError

from countdown_api import scripts
from countdown_shared.store import keys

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
    script = client.register_script(scripts.ENQUEUE.source)
    try:
        slugs = client.hmget(keys.RENDER_SCREENS, device_ids)
        pooled = [device_id for device_id, slug in zip(device_ids, slugs, strict=True) if slug]
        if not pooled:
            return 0
        with client.pipeline(transaction=False) as pipe:
            for device_id in pooled:
                script(
                    keys=[keys.render_queued(device_id), keys.RENDER_JOBS],
                    args=[device_id, keys.RENDER_QUEUED_TTL_MS],
                    client=pipe,
                )
            return sum(bool(queued) for queued in pipe.execute())
    except RedisError as error:
        logger.warning(
            "Couldn't queue %d render jobs (%s); the next tick draws them", len(device_ids), type(error).__name__
        )
        return 0
