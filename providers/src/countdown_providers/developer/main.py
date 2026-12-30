"""The developer provider: each screen's developer panel, from its owner's GitHub, to `v1:developer:<device id>`.

Moved here from countdown-server's broker/providers/developer.py, writing the same keys, values and TTLs, so a screen
can't tell which wrote them. The runner hands it the subscribed devices (`v1:sub:developer`, the broker's, for the
screens with the panel on); each cycle it asks the broker's internal API once which devices to poll, with their owners'
GitHub tokens (GET /internal/providers/developer/targets), and polls those that are both. The broker leaves out the
devices whose token won't decrypt, and lists one without a token with `github_token: null`: that one still gets its AI
plans. GitHub's tokens aren't refreshed, so there's nothing to write back. A cycle the broker can't answer (restarting
behind a deploy, say) is skipped: what's published is left as it is until the next, or its TTL.

While the panel shows a release (running, or finished within github.SHOWN_AFTER), its jobs change by the minute, so the
provider polls every BURST_INTERVAL_S (interval_s, which the runner reads before each wait), asks for the screen to
refresh as fast with `v1:pace:developer:<device id>`, and queues a render of the screen after each write
(store.render_queue.enqueue_pooled), plus one more on the cycle that finds the release gone. Otherwise the pace key is
deleted and the minute's tick draws the screen.

A device whose token GitHub rate-limits isn't polled again until GitHub says (github.rate_limit_wait), and its keys are
left as they are meanwhile.

It writes its keys itself, each device's in one pipeline as soon as it's polled, and fetch() returns nothing for the
runner to write: the render it queues must come after the write, and the runner's would come after fetch() returns. The
value is the JSON countdown-server wrote, byte for byte (`fetched_at` as isoformat(), then the snapshot), which the
store contract's StoredDeveloper reads. GitHub is read through an ETag cache in the store (`v1:github-etag:<SHA-256>`,
keys.github_etag, an hour), so the provider has a synchronous client of its own beside the runner's, for its worker
thread: everything that talks to GitHub, the broker or Redis here is synchronous (requests, redis-py), so a cycle runs
in one thread (asyncio.to_thread). All the shard's devices are one batch (batch_size), so the broker is asked once a
cycle.

Nothing logged has a token or a failed request's text (which quotes its URL): the broker's errors by their own text
(the method and the status), GitHub's by their reason (log_format.error_reason).
"""

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import requests

from countdown_api import internal
from countdown_providers.base import BaseProvider
from countdown_providers.broker import InternalApiError
from countdown_providers.config import Settings
from countdown_providers.developer import ai_plans, github
from countdown_providers.runner import serve
from countdown_shared.core.log_format import configure_logging, error_reason
from countdown_shared.store import keys, render_queue

if TYPE_CHECKING:
    from collections.abc import Callable

    import redis
    from pydantic import BaseModel

    from countdown_providers.api_calls import CallCounter
    from countdown_providers.broker import InternalClient

logger = logging.getLogger(__name__)

# What a device's poll can raise besides a requests error: GitHub answering JSON of a shape the panel doesn't read.
SHAPE_ERRORS = (ValueError, KeyError, AttributeError, TypeError)
# Pull requests and builds change slowly, but a release that starts is worth catching soon. A full poll makes about
# 25 GitHub calls, but through the store's ETag cache only those whose answer changed count against the token's 5,000
# an hour.
IDLE_INTERVAL_S = 120
# While a release shows, its jobs change by the minute (and a finished one must go once its minute is up).
BURST_INTERVAL_S = 20
# The pace asked of the screen while a release shows: the fastest the broker allows (its services/pace.py's
# HINT_FLOOR_S).
PACE_S = 20
# The pace key lapses unless the next cycle renews it: three burst cycles, so one missed poll doesn't slow the screen.
PACE_TTL_S = keys.PACE_TTL_S
# Short enough that a provider down for a while shows as missing data, not stale. The store contract's, as are the
# keys.
TTL_S = keys.DEVELOPER_TTL_S
# Where the broker lists the devices to poll (the store contract's listDeveloperTargets).
TARGETS_PATH = internal.LIST_DEVELOPER_TARGETS.path()
# More than a shard will ever have: every subscribed device is one batch, so the broker is asked once a cycle.
BATCH_SIZE = 1_000_000


def snapshot(
    token: str | None, today: date, cache: redis.Redis | None = None, calls: CallCounter | None = None
) -> dict:
    """Return `{"github": ..., "plans": [...]}`, the panel's data; `github` is None without a GitHub `token`.

    GitHub is read through `cache`'s ETags when given (github.summary), and `calls` counts what it's asked. Raises
    requests.RequestException if GitHub can't be reached or refuses the token.
    """
    summary = copilot_used = None
    if token is not None:
        summary = github.summary(token, cache, calls)
        copilot_used = github.copilot_premium_requests(token, summary["login"], calls)
    return {"github": summary, "plans": ai_plans.plans(today, copilot_used, has_copilot=token is not None)}


@dataclass(frozen=True)
class Wanted:
    """A device whose developer panel is on, and its GitHub token (None until the owner gives one)."""

    device_id: str
    token: str | None


def wanted_devices(answer: dict) -> list[Wanted]:
    """Return the devices in the broker's answer from TARGETS_PATH, each with its owner's token (None for none).

    One without a token is still fetched: the plans don't need it. Raises KeyError or TypeError if the answer isn't
    the list the broker sends.
    """
    return [Wanted(target["device_id"], target["github_token"]) for target in answer["targets"]]


def release_shown(snapshot: dict) -> bool:
    """Whether the panel shows a release: one running, or one finished within github.SHOWN_AFTER.

    A finished one counts too, so the fast pace lasts until it's gone from the screen.
    """
    return bool((snapshot["github"] or {}).get("releases"))


def stored(fetched_at: datetime, snapshot: dict) -> str:
    """Return the stored JSON: when it was fetched, and the panel's data (the store contract's StoredDeveloper)."""
    return json.dumps({"fetched_at": fetched_at.isoformat(), **snapshot})


class DeveloperProvider(BaseProvider):
    """Polls every wanted device's GitHub and plans each cycle, faster while one of them shows a release."""

    id = "developer"
    name = keys.DEVELOPER
    ttl_s = TTL_S
    batch_size = BATCH_SIZE

    def __init__(self, client: InternalClient, store: redis.Redis, clock: Callable[[], float] = time.time) -> None:
        """Ask the broker through `client`, and read and write the store through `store`, a synchronous client.

        `store` decodes (decode_responses=True). `clock` gives the time in epoch seconds (a parameter for the tests).
        """
        super().__init__(is_throttled=github.is_rate_limit)
        self.client = client
        self.store = store
        self.clock = clock
        # The devices whose last poll saw a release to show. A device whose poll fails stays as it was, so one
        # hiccup from GitHub doesn't slow the screen in the middle of a release. Kept for the process's life, as the
        # runner keeps the provider.
        self._running: set[str] = set()
        # Device -> when its token may be used again, after GitHub rate-limited it. Per device, as GitHub's limits are
        # per token.
        self._backoff_until: dict[str, float] = {}
        # When the last cycle ran: the runner doesn't run one while nothing is subscribed, so a burst left from before
        # then would never end.
        self._cycled_at = float("-inf")

    @property
    def interval_s(self) -> float:
        """Return BURST_INTERVAL_S while any device shows a release, else IDLE_INTERVAL_S."""
        bursting = self._running and self.clock() - self._cycled_at < IDLE_INTERVAL_S
        return BURST_INTERVAL_S if bursting else IDLE_INTERVAL_S

    def output_key(self, item_id: str) -> str:
        """Return `v1:developer:<device id>`, the key this provider writes for the device (itself, see the module)."""
        return keys.developer(item_id)

    async def fetch(self, ids: list[str]) -> dict[str, BaseModel]:
        """Poll the devices among `ids` the broker lists, writing each as it's polled; return nothing to write."""
        await asyncio.to_thread(self.run_cycle, ids)
        return {}

    def run_cycle(self, ids: list[str]) -> int:
        """Poll every device among `ids` the broker lists and write it (and its pace); return how many keys it wrote.

        Raises RedisError if the store can't be written, which fails the cycle (the runner logs it).
        """
        self._cycled_at = self.clock()
        try:
            targets = wanted_devices(self.client.get_json(TARGETS_PATH))
        except InternalApiError as e:
            # Nothing is written or deleted, and the burst goes on: a broker restarting behind a deploy mustn't blank
            # the panels. The message has only the method and the status, never the tokens.
            logger.warning("Developer: couldn't get the devices to poll (%s); trying again next tick", e)
            return 0
        except KeyError, TypeError:
            # Not the answer's text: it would have the tokens.
            logger.warning("Developer: the broker's list of devices to poll wasn't one; trying again next tick")
            return 0
        subscribed = set(ids)
        wanted = [want for want in targets if want.device_id in subscribed]
        self._running &= {want.device_id for want in wanted}
        now = self.clock()
        self._backoff_until = {d: until for d, until in self._backoff_until.items() if until > now}
        written = sum(self._poll_device(want) for want in wanted)
        logger.debug("Developer: wrote %d keys for %d devices", written, len(wanted))
        return written

    def _poll_device(self, want: Wanted) -> int:
        now = self.clock()
        if now < self._backoff_until.get(want.device_id, 0):
            logger.debug("Developer: skipping device %s, rate-limited by GitHub", want.device_id)
            return 0
        fetched_at = datetime.fromtimestamp(now, UTC)
        try:
            panel = snapshot(want.token, fetched_at.date(), self.store, self.calls)
        except requests.RequestException as e:
            # Its keys aren't refreshed, so they expire (and the panel says it can't connect) if this keeps up.
            if (wait := github.rate_limit_wait(e, now)) is not None:
                self._backoff_until[want.device_id] = now + wait
                self.calls.wait_until(datetime.fromtimestamp(now + wait, UTC))
                logger.warning(
                    "Developer: GitHub is rate-limiting device %s's token; polling it again in %ds",
                    want.device_id,
                    wait,
                )
            else:
                logger.warning("Developer: GitHub for device %s: %s", want.device_id, error_reason(e))
            return 0
        except SHAPE_ERRORS as e:
            # Not the text, which could quote what GitHub answered.
            logger.warning("Developer: GitHub's answer for device %s: %s", want.device_id, error_reason(e))
            return 0
        running = release_shown(panel)
        # The cycle that finds the release gone ends the burst: one last render takes it off the screen.
        bursting = running or want.device_id in self._running
        if running:
            self._running.add(want.device_id)
        else:
            self._running.discard(want.device_id)
        pace_key = keys.pace(keys.DEVELOPER, want.device_id)
        with self.store.pipeline(transaction=False) as pipe:
            pipe.set(keys.developer(want.device_id), stored(fetched_at, panel), ex=TTL_S)
            if running:
                pipe.set(pace_key, PACE_S, ex=PACE_TTL_S)
            else:
                pipe.delete(pace_key)
            pipe.execute()
        if bursting:
            # After the write, so the render reads the new data. Never raises: the tick draws the screen anyway.
            render_queue.enqueue_pooled(self.store, [want.device_id])
        return 1 + running


def main() -> None:
    """Run the `countdown-provider-developer` console script."""
    configure_logging()
    settings = Settings.from_env()
    client = settings.broker()
    if not client.has_token:
        # It still starts (the image's smoke test runs it so): each cycle logs that the broker can't be asked.
        logger.warning("No INTERNAL_API_TOKEN: the broker can't be asked which devices to poll, so nothing is written")
    asyncio.run(serve(DeveloperProvider(client, settings.sync_redis()), settings))


if __name__ == "__main__":
    main()
