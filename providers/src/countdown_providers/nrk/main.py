"""The NRK provider: each touchscreen's podcasts, read from its owner's NRK account, written to `v1:podcasts:<device>`.

Moved here from countdown-server (its broker/providers/nrk.py), writing the same key, value (the store contract's
StoredPodcasts) and TTL, so a screen can't tell which wrote it. It reads nothing of the broker's database: the broker's
internal API (countdown-server's routes/internal/nrk.py, through broker.InternalClient) gives it its targets, and a
short-lived NRK token for each owner, which the broker renews with the session's cookies; those never leave the broker.

For every device in `v1:sub:nrk` that is among the targets, it reads, every INTERVAL_S:

- the owner's NRK favourites, keeping the podcasts, then the device's pinned shows that aren't among them;
- each show's title and square picture, and its newest MAX_EPISODES episodes, from NRK's catalogue (no login);
- the owner's progress on those episodes, in one call per show (the `progresses` link the episodes page has);

and returns them as StoredPodcasts for the runner to write. `v1:sub:nrk` (touchscreens with podcasts on whose owner may
use them and has NRK linked, as the broker writes it on every save) is what applies the podcasts permission: the
targets don't, so a target that isn't in it is never read.

What's read in a cycle is shared by the devices it's read for: a show's catalogue by all of them, an owner's token,
favourites and progress by all of theirs. So the whole shard is one batch (batch_size), and the targets and each
owner's token are asked for once a cycle. (Sharding is by device: an owner whose devices are in two shards is asked
for by each.)

A token NRK refuses is renewed once a cycle (`{"renew": true}`) and the call asked again. A session NRK refuses to
renew is unlinked by the broker, which deletes its devices' lists with it, and answers 404 `not_linked`: the owner's
devices are skipped. When the internal API can't answer, the cycle (for the targets) or the owner (for a token) is
skipped, and what was stored is kept until its TTL; so is a device whose owner's favourites or a show can't be read. A
show NRK no longer has is left out.

A cycle a config save started (`v1:sub:changed`, between ticks) only reads the devices that are new, whose owner or
pins changed, or whose list is gone (linking NRK again deletes it). The runner doesn't say what started a cycle, so a
device counts as read this tick if it was read less than INTERVAL_S - TICK_SLACK_S ago.

Nothing logged names an owner, their NRK id, a token, a show or what NRK answered: the internal client's errors have
only the method and the status, and NRK's (nrk.client) only the step and the status.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import requests

from countdown_api import internal
from countdown_api import keys as store_keys
from countdown_api.models import PodcastProgress, StoredPodcasts
from countdown_providers.api_calls import CallCounter
from countdown_providers.broker import InternalApiError
from countdown_providers.config import Settings
from countdown_providers.nrk import client as nrk
from countdown_providers.nrk import podcasts
from countdown_providers.runner import serve
from countdown_shared.core.log_format import configure_logging

if TYPE_CHECKING:
    from collections.abc import Callable

    from redis.asyncio import Redis

    from countdown_providers.broker import InternalClient

logger = logging.getLogger(__name__)

# Every quarter of an hour: new episodes and progress made elsewhere show within one.
INTERVAL_S = 15 * 60
# A device read this much less than INTERVAL_S ago counts as read at the last tick: a tick's cycle starts on the tick,
# give or take the event loop's timer, so its devices were read a whole interval ago, not more.
TICK_SLACK_S = 60
# More than a shard ever has: every subscribed device is one batch, so a cycle shares what it reads (see the module).
ONE_BATCH = 1_000_000
# The store contract's listNrkTargets.
TARGETS_PATH = internal.LIST_NRK_TARGETS.path()


def token_path(owner: str) -> str:
    """Return the internal API's path for the owner's NRK token (the store contract's getNrkToken)."""
    return internal.GET_NRK_TOKEN.path(owner_id=owner)


@dataclass(frozen=True)
class Wanted:
    """A target: a device, its owner, whose NRK it reads, and the shows pinned to it."""

    device_id: str
    owner: str
    pinned: tuple[str, ...]


@dataclass(frozen=True)
class _Read:
    """What a device was last read for, and when (by the provider's clock)."""

    want: Wanted
    at: float


class _OwnerSkippedError(Exception):
    """The broker gave no token for the owner: not linked, or the internal API failed. Their devices keep theirs."""


@dataclass
class _Cycle:
    """What one cycle has read, so the devices it's read for share it."""

    # By owner: their token and NRK id, or None when the broker gave none; and whether it's been renewed.
    tokens: dict[str, tuple[str, str] | None] = field(default_factory=dict)
    renewed: set[str] = field(default_factory=set)
    shows: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    unreadable: set[str] = field(default_factory=set)
    favourites: dict[str, list[str] | None] = field(default_factory=dict)
    progress: dict[tuple[str, str], dict[str, PodcastProgress] | None] = field(default_factory=dict)


class NrkProvider:
    """Reads every subscribed touchscreen's podcasts from NRK each cycle."""

    id = "nrk"
    name = store_keys.NRK
    ttl_s = store_keys.PODCASTS_TTL_S
    interval_s = INTERVAL_S
    batch_size = ONE_BATCH

    def __init__(
        self,
        client: InternalClient,
        redis: Redis,
        *,
        clock: Callable[[], float] = time.time,
        session: requests.Session | None = None,
    ) -> None:
        """Ask the broker through `client` (this provider's own); `redis` is the runner's, to see what's stored.

        NRK is asked through `session` (a new one by default), used only from the worker thread. `clock` gives the
        time in epoch seconds (for the tests).
        """
        self.client = client
        self.redis = redis
        self.clock = clock
        self.session = session or requests.Session()
        self.calls = CallCounter()
        # By device id: what it was last read for, and when, so a nudge reads only the devices that changed.
        self._read: dict[str, _Read] = {}

    def output_key(self, item_id: str) -> str:
        """Write to `v1:podcasts:<device id>`."""
        return store_keys.podcasts(item_id)

    async def fetch(self, ids: list[str]) -> dict[str, StoredPodcasts]:
        """Read the podcasts of the devices among `ids` that are targets and due; leave out those that can't be read.

        Nothing raises: a cycle the broker can't give the targets for returns nothing, and what's stored stays.
        """
        now = self.clock()
        try:
            targets = await asyncio.to_thread(self._targets)
        except InternalApiError as error:
            # What's stored stays, and so does what each device was last read for. The error has only the method and
            # the status.
            logger.warning("NRK: couldn't get the targets (%s); trying again next tick", error)
            return {}
        asked = set(ids)
        wanted = sorted((want for want in targets if want.device_id in asked), key=lambda want: want.device_id)
        for gone in set(self._read) - {want.device_id for want in wanted}:
            del self._read[gone]
        due = await self._due(wanted, now)
        results = await asyncio.to_thread(self._read_all, due) if due else {}
        for want in due:
            if want.device_id in results:
                self._read[want.device_id] = _Read(want, now)
        logger.debug("NRK: read %d of %d devices (%d due)", len(results), len(wanted), len(due))
        return results

    def _targets(self) -> list[Wanted]:
        """Return the broker's targets. Raises InternalApiError when it can't give them, or gives something else."""
        answer = self.client.get_json(TARGETS_PATH)
        try:
            targets = answer["targets"]
            if not isinstance(targets, list):
                raise TypeError  # noqa: TRY301 -- handled with the others below
            return [
                Wanted(_text(target["device_id"]), _text(target["owner_id"]), tuple(map(_text, target["pinned"])))
                for target in targets
            ]
        except KeyError, TypeError:
            msg = "Internal API: the NRK targets weren't as expected"
            raise InternalApiError(msg) from None

    async def _due(self, wanted: list[Wanted], now: float) -> list[Wanted]:
        """Return the devices to read: all but those read this tick for what they want now, whose list is still stored.

        A re-link (or an unlink and link again) deletes the list without changing what the device wants.
        """
        fresh = [
            want
            for want in wanted
            if (read := self._read.get(want.device_id)) is not None
            and read.want == want
            and now - read.at < self.interval_s - TICK_SLACK_S
        ]
        if not fresh:
            return wanted
        async with self.redis.pipeline(transaction=False) as pipe:
            for want in fresh:
                pipe.exists(store_keys.podcasts(want.device_id))
            stored = await pipe.execute()
        skipped = {want.device_id for want, there in zip(fresh, stored, strict=True) if there}
        return [want for want in wanted if want.device_id not in skipped]

    def _read_all(self, due: list[Wanted]) -> dict[str, StoredPodcasts]:
        """Read each device's podcasts, in a worker thread; leave out those that can't be read."""
        cycle = _Cycle()
        results = {}
        for want in due:
            try:
                shows = self._shows(want, cycle)
            except _OwnerSkippedError:
                # Unlinked (its list went with the session), or the broker couldn't say: it keeps what it had.
                continue
            if shows is None:
                continue
            fetched_at = datetime.fromtimestamp(self.clock(), UTC)
            results[want.device_id] = StoredPodcasts.model_validate({"fetched_at": fetched_at, "shows": shows})
        return results

    def _shows(self, want: Wanted, cycle: _Cycle) -> list[dict[str, Any]] | None:
        """Return the device's shows, in order, with the owner's progress; None when NRK couldn't be read for them."""
        if want.owner not in cycle.favourites:
            try:
                cycle.favourites[want.owner] = self._call(
                    want.owner, lambda token, user_id: nrk.favourites(token, user_id, session=self.session), cycle
                )
            except nrk.NrkError as error:
                logger.warning("NRK: couldn't read an owner's favourites: %s", error)
                cycle.favourites[want.owner] = None
        answer = cycle.favourites[want.owner]
        if answer is None:
            return None
        favourites = podcasts.favourite_podcasts(answer)
        listed = [(podcast_id, False) for podcast_id in favourites]
        listed += [(podcast_id, True) for podcast_id in want.pinned if podcast_id not in favourites]
        shows = []
        for podcast_id, pinned in listed:
            if podcast_id in cycle.unreadable:
                return None
            try:
                show = self._show(podcast_id, cycle)
            except nrk.NrkError as error:
                logger.warning("NRK: couldn't read a show: %s", error)
                cycle.unreadable.add(podcast_id)
                return None
            if show is None:
                continue
            progress = self._progress(want.owner, podcast_id, show, cycle)
            if progress is None:
                return None
            shows.append(podcasts.with_progress({**show["show"], "pinned": pinned}, progress))
        return shows

    def _show(self, podcast_id: str, cycle: _Cycle) -> dict[str, Any] | None:
        """Return the show's catalogue (its PodcastShow and the episodes page's progresses link); None for none.

        Raises nrk.NrkError when NRK can't be asked.
        """
        if podcast_id not in cycle.shows:
            try:
                episodes = nrk.episodes(podcast_id, podcasts.MAX_EPISODES, session=self.session)
                catalogue = nrk.podcast(podcast_id, session=self.session)
                show = podcasts.show_of(podcast_id, catalogue, episodes, pinned=False)
                cycle.shows[podcast_id] = {"show": show, "progresses": podcasts.progresses_link(episodes)}
            except nrk.NotFoundError:
                logger.info("NRK: has no show a device lists; leaving it out")
                cycle.shows[podcast_id] = None
        return cycle.shows[podcast_id]

    def _progress(
        self, owner: str, podcast_id: str, show: dict[str, Any], cycle: _Cycle
    ) -> dict[str, PodcastProgress] | None:
        """Return the owner's progress on the show's episodes, by episode id; None when NRK couldn't be asked."""
        key = (owner, podcast_id)
        if key not in cycle.progress:
            href = show["progresses"]
            episode_ids = [episode["id"] for episode in show["show"]["episodes"]]
            answer = None
            try:
                if href and episode_ids:
                    answer = self._call(
                        owner,
                        lambda token, user_id: nrk.progresses(token, user_id, href, session=self.session),
                        cycle,
                    )
            except nrk.NotFoundError:
                answer = None
            except nrk.NrkError as error:
                logger.warning("NRK: couldn't read an owner's progress on a show: %s", error)
                cycle.progress[key] = None
                return None
            cycle.progress[key] = podcasts.progress_by_episode(answer, episode_ids)
        return cycle.progress[key]

    def _call[T](self, owner: str, ask: Callable[[str, str], T], cycle: _Cycle) -> T:
        """Return what `ask(token, NRK id)` answers for the owner; a refused token is renewed and asked again, once.

        Only once a cycle for an owner: each renewal spends their session's cookies. Raises _OwnerSkippedError when
        the broker gives no token, and nrk.client's errors as `ask` raises them.
        """
        token, nrk_user_id = self._token(owner, cycle)
        try:
            return ask(token, nrk_user_id)
        except nrk.SessionRefusedError:
            if owner in cycle.renewed:
                raise
            cycle.renewed.add(owner)
            cycle.tokens[owner] = self._ask_token(owner, renew=True)
            token, nrk_user_id = self._token(owner, cycle)
            return ask(token, nrk_user_id)

    def _token(self, owner: str, cycle: _Cycle) -> tuple[str, str]:
        """Return the owner's token and NRK id, asked of the broker once a cycle; raise _OwnerSkippedError for none."""
        if owner not in cycle.tokens:
            cycle.tokens[owner] = self._ask_token(owner, renew=False)
        token = cycle.tokens[owner]
        if token is None:
            raise _OwnerSkippedError
        return token

    def _ask_token(self, owner: str, *, renew: bool) -> tuple[str, str] | None:
        """Return the owner's token and NRK id from the broker (renewed first if `renew`); None when it gives none.

        Neither the owner nor anything the broker answered is logged: the internal client's errors have only the
        method and the status.
        """
        try:
            answer = self.client.post_json(token_path(owner), {"renew": renew})
        except InternalApiError as error:
            if error.status == HTTPStatus.NOT_FOUND and error.error == "not_linked":
                logger.info("NRK: an owner's NRK isn't linked any more; skipping their devices")
            else:
                logger.warning("NRK: couldn't get an owner's NRK token (%s); skipping their devices", error)
            return None
        token, nrk_user_id = answer.get("access_token"), answer.get("nrk_user_id")
        if not isinstance(token, str) or not isinstance(nrk_user_id, str):
            logger.warning("NRK: couldn't get an owner's NRK token (not as expected); skipping their devices")
            return None
        return token, nrk_user_id


def _text(value: object) -> str:
    """Return `value` if it's a string; raise TypeError otherwise."""
    if not isinstance(value, str):
        raise TypeError
    return value


def main() -> None:
    """Run the `countdown-provider-nrk` console script."""
    configure_logging()
    settings = Settings.from_env()
    client = settings.broker()
    if not client.has_token:
        # It still starts (the image's smoke test runs every provider without one); every cycle then says why it
        # wrote nothing.
        logger.warning("No INTERNAL_API_TOKEN: the broker can't be asked for the targets, so no podcasts are written")
    # One client for the runner and the lists the provider checks are stored.
    redis = settings.redis()
    provider = NrkProvider(client, redis)
    provider.calls.watch(provider.session)
    asyncio.run(serve(provider, settings, redis=redis))


if __name__ == "__main__":
    main()
