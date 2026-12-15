"""The parcel provider: each screen's parcels, read from the owner's Parcel account and written to the shared store.

Moved here from countdown-server's broker/providers/parcel.py, writing the same keys, values and TTLs, so a screen
can't tell which wrote them. The runner hands it the subscribed devices (`v1:sub:parcel`, the broker's: the screens
showing parcels whose owner has a Parcel API key). Each cycle it asks the broker's internal API once for the devices to
poll (GET /internal/providers/parcel/targets): each with its owner's key (decrypted by the broker, which leaves out one
that won't decrypt), the time zone its screen goes by and which parcels it shows; it polls those that are both. For
each it asks Parcel for the owner's active deliveries with the owner's own key, and writes them to
`v1:parcels:<device id>` (the store contract's ParcelList) and whether Parcel took the key to
`v1:parcels-status:<device id>` (ParcelsLinkStatus). If the broker can't be asked (or answers something unexpected), the
cycle does nothing: what's stored stays until it expires, and the keys refused or backed off stay so.

Parcel allows 20 requests an hour per key. A cycle runs every INTERVAL_S, and a device is only asked in the hours its
screen is awake (POLL_FROM_HOUR..POLL_UNTIL_HOUR, in its time zone), so a key sees about three requests an hour by day
and none overnight. A cycle started early by `v1:sub:changed` (some config was saved) only asks the devices whose key is
new or changed, or whose status key is gone: the config save deletes `v1:parcels` and `v1:parcels-status` whenever a
key is posted, so a missing status is the signal to try the key afresh (a refused one too). A tick holds every key to
MIN_GAP_S between requests. The runner doesn't say which a cycle is, so the provider listens on `v1:sub:changed` too,
as countdown-server's loop did: a cycle with a message since the last is a nudge's (fetch). The first, as the process
starts, is a tick's.

A 401 writes `invalid_key` and stops asking that key until the next nudge; a 429 writes `rate_limited` and leaves the
key alone until Parcel says (or BACKOFF_S). Any other failure only loses that device's poll: its parcels expire if it
keeps failing. When a device's parcels change, its screen is queued for a render (render_jobs), after the write.

Parcel's answer has no "delivered" list in the active view, so a parcel that was there last time and now isn't (or now
says delivered) is kept as delivered for the screen's parcels_kept_hours, so the screen can show that it arrived. The
previous list is read back from the store, so a restart forgets nothing. A screen with a parcels_days_ahead only gets
the parcels expected within that many days of today (see in_window); a nudge after either setting changed redraws the
list from the last answer, without asking Parcel again.

It writes its keys itself, in one pipeline per device as before, and fetch() returns nothing for the runner to write:
a refused key writes only the status, with its own TTL, and the render it queues must come after the write. Everything
here (Parcel, the broker, the store) is synchronous (requests, redis-py, with a client of the provider's own), so a
cycle runs in one worker thread (asyncio.to_thread); all the shard's devices are one batch (batch_size), so the broker
is asked once a cycle. What it remembers between cycles (the keys asked, refused and backed off) lives as long as the
process, as the runner keeps the provider.

Nothing logged has a key, Parcel's or the broker's answer, or a URL: the errors' own texts here say only what failed.
"""

import asyncio
import functools
import logging
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import requests
from redis import RedisError

from countdown_api import internal
from countdown_api import keys as api_keys
from countdown_api import models as store_models
from countdown_providers.broker import InternalApiError
from countdown_providers.config import Settings
from countdown_providers.developer import render_jobs, sync_redis
from countdown_providers.parcel import client as parcel_client
from countdown_providers.runner import serve
from countdown_shared.core.log_format import configure_logging, error_reason
from countdown_shared.store import keys

if TYPE_CHECKING:
    from collections.abc import Callable

    import redis
    from pydantic import BaseModel
    from redis.client import PubSub

    from countdown_providers.broker import InternalClient

logger = logging.getLogger(__name__)

# Every 20 minutes by day: three requests an hour of the 20 Parcel allows, and a parcel's change shows within about a
# quarter of an hour.
INTERVAL_S = 20 * 60
# The hours of the day, in the device's time zone, that its parcels are polled in: 06:00 up to 23:00.
POLL_FROM_HOUR = 6
POLL_UNTIL_HOUR = 23
# No key is asked twice within this, however many config saves nudge the provider: at most 12 an hour of the 20.
MIN_GAP_S = 5 * 60
# How long a rate-limited key is left alone when Parcel doesn't say.
BACKOFF_S = 60 * 60
# The longest a key is left alone, whatever Parcel asks for.
MAX_BACKOFF_S = 6 * 60 * 60
# How long a parcel seen delivered stays in the list, for a screen without parcels_kept_hours (one saved before it was
# added has the same 4).
DELIVERED_KEPT_S = 4 * 60 * 60
# Shown whatever day they're expected: the parcel is on its way today, or needs the owner.
ALWAYS_SHOWN = frozenset({"out_for_delivery", "exception"})
# How long Parcel's carrier names are kept: the list changes daily.
CARRIERS_TTL_S = 24 * 60 * 60
TTL_S = keys.PARCELS_TTL_S
STATUS_TTL_S = api_keys.PARCELS_STATUS_TTL_S
# Where the broker lists the devices to poll (the store contract's listParcelTargets).
TARGETS_PATH = internal.LIST_PARCEL_TARGETS.path()
# More than a shard will ever have: every subscribed device is one batch, so the broker is asked once a cycle.
BATCH_SIZE = 1_000_000

# Parcel's status codes (docs: api-view-deliveries) as the store contract's statuses. A code not here is "unknown".
STATUSES = {
    0: "delivered",
    1: "unknown",  # frozen: no update for a long time
    2: "in_transit",
    3: "exception",  # awaiting pickup by the recipient: held, and needs the owner
    4: "out_for_delivery",
    5: "unknown",  # not found
    6: "exception",  # failed delivery attempt
    7: "exception",
    8: "ordered",  # the carrier has the information but not the parcel
}


def polling_hours(now: datetime, zone: str) -> bool:
    """Whether `now` is within the hours a device in `zone` is polled."""
    return POLL_FROM_HOUR <= now.astimezone(ZoneInfo(zone)).hour < POLL_UNTIL_HOUR


def _expected_date(delivery: dict[str, Any], zone: ZoneInfo) -> date | None:
    """Return the day Parcel expects the delivery: from its epoch time in `zone` when it has one, else its date."""
    stamp = delivery.get("timestamp_expected")
    if isinstance(stamp, int) and not isinstance(stamp, bool):
        return datetime.fromtimestamp(stamp, zone).date()
    text = delivery.get("date_expected")
    if isinstance(text, str):
        try:
            # Parcel says the date has no zone, and not what format: ISO with a date, or a date and a time.
            return datetime.fromisoformat(text.strip()).date()
        except ValueError:
            return None
    return None


def identity(parcel: dict[str, Any]) -> tuple[str, str]:
    """Return what makes a parcel the same one from one poll to the next: its carrier and tracking number."""
    return parcel["carrier"], parcel["tracking_number"]


def parcels_from(  # noqa: PLR0913 -- the screen's retention is one more input of the same merge
    deliveries: list[dict[str, Any]],
    carriers: dict[str, str],
    previous: list[dict[str, Any]],
    now: datetime,
    zone: str,
    *,
    kept_s: int = DELIVERED_KEPT_S,
) -> list[dict[str, Any]]:
    """Return the stored parcels (ParcelList's) from Parcel's active `deliveries` and the `previous` stored ones.

    A parcel's `updated_at` is when this provider last saw it change status (Parcel's own event dates have no stated
    format): kept from `previous` while its status is the same, else `now`. A delivered one stays for `kept_s`. Ordered
    by expected date, undated last.
    """
    tz = ZoneInfo(zone)
    before = {identity(p): p for p in previous}
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for delivery in deliveries:
        code, number = delivery.get("carrier_code"), delivery.get("tracking_number")
        if not isinstance(code, str) or not isinstance(number, str) or not number:
            continue
        carrier = carriers.get(code) or code.upper()
        status = STATUSES.get(delivery.get("status_code"), "unknown")
        description = delivery.get("description")
        expected = _expected_date(delivery, tz)
        parcel = {
            "description": description if isinstance(description, str) and description else number,
            "carrier": carrier,
            "tracking_number": number,
            "status": status,
            "expected_date": expected.isoformat() if expected else None,
            "updated_at": now.isoformat(),
        }
        old = before.get((carrier, number))
        if old and old["status"] == status:
            parcel["updated_at"] = old["updated_at"]
        found[(carrier, number)] = parcel
    # Active deliveries only: one that has gone from the answer was delivered (or deleted in the app, which the API
    # can't tell apart), and shows as delivered for a while.
    for ident, old in before.items():
        if ident not in found and old["status"] != "delivered":
            found[ident] = {**old, "status": "delivered", "updated_at": now.isoformat()}
        elif ident not in found:
            found[ident] = old
    kept = [
        p
        for p in found.values()
        if p["status"] != "delivered" or now - datetime.fromisoformat(p["updated_at"]) < timedelta(seconds=kept_s)
    ]
    return sorted(kept, key=lambda p: (p["expected_date"] is None, p["expected_date"] or ""))


def in_window(parcels: list[dict[str, Any]], now: datetime, zone: str, days_ahead: int | None) -> list[dict[str, Any]]:
    """Return the `parcels` a screen showing `days_ahead` days past today (None: any day) shows.

    Those expected by then (late ones too), delivered ones (parcels_from keeps them as long as the screen asks), and
    ALWAYS_SHOWN ones. An undated parcel isn't known to come in time, so only a screen showing any day gets it.
    """
    if days_ahead is None:
        return parcels
    last = (now.astimezone(ZoneInfo(zone)).date() + timedelta(days=days_ahead)).isoformat()
    return [
        p
        for p in parcels
        if p["status"] == "delivered"
        or p["status"] in ALWAYS_SHOWN
        or (p["expected_date"] is not None and p["expected_date"] <= last)
    ]


def validated(parcels: list[dict[str, Any]], now: datetime) -> str:
    """Return the ParcelList JSON for `parcels`, checked against the store contract's model."""
    return store_models.ParcelList.model_validate({"fetched_at": now.isoformat(), "parcels": parcels}).model_dump_json(
        exclude_none=False
    )


@dataclass(frozen=True)
class Wanted:
    """A device the broker lists, its owner's key, the time zone its screen goes by and which parcels it shows."""

    device_id: str
    api_key: str
    zone: str
    days_ahead: int | None = None
    kept_s: int = DELIVERED_KEPT_S

    @property
    def window(self) -> tuple[int | None, int]:
        """Return the settings that pick the screen's parcels: a change to them redraws its list."""
        return self.days_ahead, self.kept_s


class TargetsError(ValueError):
    """The broker's list of devices isn't in the shape its internal route gives. Its message has none of it."""


def _int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def wanted_from(answer: dict[str, Any]) -> list[Wanted]:
    """Return the devices to poll from the broker's answer; raise TargetsError if any of it isn't as expected."""
    targets = answer.get("targets")
    if not isinstance(targets, list):
        msg = "no list of targets"
        raise TargetsError(msg)
    wanted = []
    for target in targets:
        if not isinstance(target, dict):
            msg = "a target isn't an object"
            raise TargetsError(msg)
        device_id, api_key, zone = target.get("device_id"), target.get("api_key"), target.get("timezone")
        days_ahead, kept_hours = target.get("days_ahead"), target.get("kept_hours")
        if not (
            isinstance(device_id, str)
            and isinstance(api_key, str)
            and isinstance(zone, str)
            and (days_ahead is None or _int(days_ahead))
            and _int(kept_hours)
        ):
            msg = "a target's fields aren't as expected"
            raise TargetsError(msg)
        kept_s = kept_hours * 60 * 60
        wanted.append(Wanted(device_id, api_key, zone, days_ahead, kept_s))
    return wanted


class ParcelProvider:
    """Asks Parcel for every subscribed device's active deliveries each cycle, in the device's waking hours."""

    name = api_keys.PARCEL
    ttl_s = TTL_S
    interval_s = INTERVAL_S
    batch_size = BATCH_SIZE

    def __init__(
        self,
        client: InternalClient,
        store: redis.Redis,
        *,
        clock: Callable[[], float] = time.time,
        deliveries: Callable[[str], list[dict[str, Any]]] = parcel_client.deliveries,
        carrier_names: Callable[[], dict[str, str]] = parcel_client.carrier_names,
    ) -> None:
        """Ask the broker through `client`, Parcel with `deliveries` and `carrier_names`, the store through `store`.

        `store` is a synchronous client that decodes (decode_responses=True). `clock` gives the time in epoch seconds
        (a parameter for the tests).
        """
        self.client = client
        self.store = store
        self.clock = clock
        self._deliveries = deliveries
        self._carrier_names = carrier_names
        # Subscribed to `v1:sub:changed` on the first cycle, to tell a nudge's cycle from a tick's (see _nudged).
        self._pubsub: PubSub | None = None
        # By device id: the key last asked with (kept in memory only), when, and the screen's window then.
        self._asked: dict[str, tuple[str, float, tuple[int | None, int]]] = {}
        # Devices whose key Parcel refused, by the key: not asked again until a nudge.
        self._refused: dict[str, str] = {}
        # Device -> when its key may be asked again, after Parcel rate-limited it.
        self._backoff_until: dict[str, float] = {}
        self._carriers: dict[str, str] = {}
        self._carriers_at = float("-inf")
        # By key: the deliveries Parcel last gave for it, and when. The key is the owner's account's, so all their
        # screens have the same one, and a screen asking within MIN_GAP_S of another reuses its answer.
        self._answers: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    def output_key(self, item_id: str) -> str:
        """Return `v1:parcels:<device id>`, the key this provider writes for the device (itself, see the module)."""
        return keys.parcels(item_id)

    async def fetch(self, ids: list[str]) -> dict[str, BaseModel]:
        """Poll the devices among `ids` the broker lists, writing each as it's polled; return nothing to write.

        Whether a config save started the cycle is told from the messages on `v1:sub:changed` (see _nudged).
        """
        await asyncio.to_thread(self._fetch_blocking, ids)
        return {}

    def _fetch_blocking(self, ids: list[str]) -> int:
        return self.run_cycle(ids, nudged=self._nudged())

    def _nudged(self) -> bool:
        """Whether a message came on `v1:sub:changed` since the last cycle: a config save, which woke the runner.

        The runner wakes on the same message, and reads the subscriptions before fetch() asks, so it's here by then;
        one that comes during a cycle runs another, which sees it. The first cycle subscribes, and is a tick's, as the
        process's first was in countdown-server's loop. If Redis drops the subscription, the cycle is a tick's, and the
        next subscribes again.
        """
        if self._pubsub is None:
            pubsub = self.store.pubsub()
            try:
                pubsub.subscribe(keys.SUB_CHANGED)
            except RedisError as e:
                pubsub.close()
                logger.warning(
                    "Parcel: couldn't listen on %s (%s); trying again next cycle", keys.SUB_CHANGED, error_reason(e)
                )
                return False
            self._pubsub = pubsub
            return False
        nudged = False
        try:
            # Every message that's waiting (and the subscription's own confirmation, at first), none waited for.
            while (message := self._pubsub.get_message(timeout=0)) is not None:
                nudged = nudged or message["type"] == "message"
        except RedisError as e:
            self._pubsub.close()
            self._pubsub = None
            logger.warning("Parcel: lost %s (%s); listening again next cycle", keys.SUB_CHANGED, error_reason(e))
            return False
        return nudged

    def run_cycle(self, ids: list[str], *, nudged: bool) -> int:
        """Ask Parcel for every device among `ids` that is due and write it; return how many keys were written.

        `nudged`: whether a config save started the cycle, rather than a tick. Raises RedisError if the store can't be
        read or written, which fails the cycle (the runner logs it).
        """
        try:
            targets = wanted_from(self.client.get_json(TARGETS_PATH))
        except (InternalApiError, TargetsError) as e:
            # Before anything is forgotten below: an empty list here would ask the refused and backed-off keys again.
            # The message has neither the URL nor the answer.
            logger.warning("Parcel: couldn't list the devices to poll (%s); trying again next tick", e)
            return 0
        subscribed = set(ids)
        wanted = [want for want in targets if want.device_id in subscribed]
        current = {want.device_id for want in wanted}
        for state in (self._asked, self._refused, self._backoff_until):
            for gone in set(state) - current:
                del state[gone]
        written = 0
        for want in wanted:
            if self._due(want, nudged=nudged):
                written += self._poll_device(want, nudged=nudged)
        logger.debug("Parcel: wrote %d keys for %d devices", written, len(wanted))
        return written

    def _due(self, want: Wanted, *, nudged: bool) -> bool:
        """Whether this cycle asks Parcel for the device.

        Never while it is backed off. A cycle a config save started asks, at any hour and whatever the gap (the owner
        just acted, and saves are few), only when the key is new or changed, the status key is gone (the save deleted
        it), or the screen's window changed (redrawn from the last answer, see _poll_device). A tick asks in the
        device's waking hours, unless it asked a moment ago or Parcel refused the key.
        """
        now = self.clock()
        if now < self._backoff_until.get(want.device_id, 0):
            return False
        asked = self._asked.get(want.device_id)
        if nudged:
            return asked is None or self._key_is_new(want, asked) or asked[2] != want.window
        if asked and now - asked[1] < MIN_GAP_S:
            return False
        if self._refused.get(want.device_id) == want.api_key:
            return False
        return polling_hours(datetime.fromtimestamp(now, UTC), want.zone)

    def _key_is_new(self, want: Wanted, asked: tuple[str, float, tuple[int | None, int]] | None) -> bool:
        """Whether Parcel hasn't been asked with the device's key, or the config save deleted its status since."""
        return (
            asked is None or asked[0] != want.api_key or not self.store.exists(api_keys.parcels_status(want.device_id))
        )

    def _carrier_names_now(self, now: float) -> dict[str, str]:
        """Return Parcel's carrier names, asked for again once a day; the last ones (or none) if it can't be asked."""
        if now - self._carriers_at >= CARRIERS_TTL_S:
            self._carriers_at = now
            try:
                self._carriers = self._carrier_names()
            except parcel_client.ParcelError as e:
                logger.warning("Parcel: %s; using the carriers' codes", e)
        return self._carriers

    def _poll_device(self, want: Wanted, *, nudged: bool) -> int:
        now = self.clock()
        stamp = datetime.fromtimestamp(now, UTC)
        # A nudge for a changed window only redraws, from the last answer while it's recent.
        fresh = nudged and self._key_is_new(want, self._asked.get(want.device_id))
        self._asked[want.device_id] = (want.api_key, now, want.window)
        try:
            deliveries = self._deliveries_for(want.api_key, now, fresh=fresh)
        except parcel_client.InvalidKeyError:
            self._refused[want.device_id] = want.api_key
            logger.warning(
                "Parcel: refused the key of device %s; not asking again until its config is saved", want.device_id
            )
            return self._write_status(want.device_id, "invalid_key")
        except parcel_client.RateLimitedError as e:
            wait = min(e.retry_after_s or BACKOFF_S, MAX_BACKOFF_S)
            self._backoff_until[want.device_id] = now + wait
            logger.warning("Parcel: rate-limiting device %s's key; asking again in %ds", want.device_id, wait)
            return self._write_status(want.device_id, "rate_limited")
        except parcel_client.ParcelError as e:
            # Its keys aren't refreshed, so they expire if this keeps up.
            logger.warning("Parcel: device %s: %s", want.device_id, e)
            return 0
        self._refused.pop(want.device_id, None)
        previous = self._previous(want.device_id)
        old = None if previous is None else previous["parcels"]
        parcels = in_window(
            parcels_from(deliveries, self._carrier_names_now(now), old or [], stamp, want.zone, kept_s=want.kept_s),
            stamp,
            want.zone,
            want.days_ahead,
        )
        with self.store.pipeline(transaction=False) as pipe:
            pipe.set(keys.parcels(want.device_id), validated(parcels, stamp), ex=TTL_S)
            pipe.set(api_keys.parcels_status(want.device_id), "ok", ex=STATUS_TTL_S)
            pipe.execute()
        if old is None or _statuses(old) != _statuses(parcels):
            # After the write, so the render reads the new data. Never raises: the tick draws the screen anyway.
            render_jobs.enqueue(self.store, [want.device_id])
        return 2

    def _deliveries_for(self, api_key: str, now: float, *, fresh: bool) -> list[dict[str, Any]]:
        """Return the key's deliveries: asked of Parcel, unless another screen of the same account just did.

        A cycle a config save started (`fresh`) always asks: the owner may have just fixed something on Parcel's side.
        """
        answered = self._answers.get(api_key)
        if not fresh and answered is not None and now - answered[0] < MIN_GAP_S:
            return answered[1]
        deliveries = self._deliveries(api_key)
        self._answers = {key: answer for key, answer in self._answers.items() if now - answer[0] < MIN_GAP_S}
        self._answers[api_key] = (now, deliveries)
        return deliveries

    def _previous(self, device_id: str) -> dict[str, Any] | None:
        """Return the device's stored ParcelList, or None if it has none (or an unreadable one)."""
        raw = self.store.get(keys.parcels(device_id))
        if raw is None:
            return None
        try:
            return store_models.ParcelList.model_validate_json(raw).model_dump(mode="json")
        except ValueError:
            return None

    def _write_status(self, device_id: str, status: str) -> int:
        """Write the link status; nothing asks a refused key again, so `invalid_key` lapses after its TTL."""
        self.store.set(api_keys.parcels_status(device_id), status, ex=STATUS_TTL_S)
        return 1


def _statuses(parcels: list[dict[str, Any]]) -> dict[tuple[str, str], str]:
    return {identity(p): p["status"] for p in parcels}


def main() -> None:
    """Run the `countdown-provider-parcel` console script."""
    configure_logging()
    settings = Settings.from_env()
    client = settings.broker()
    if not client.has_token:
        # It still starts (the image's smoke test runs it so): each cycle logs that the broker can't be asked.
        logger.warning("No INTERNAL_API_TOKEN: the broker can't be asked which devices to poll, so nothing is written")
    # A session of its own for Parcel, used only from the provider's worker thread.
    session = requests.Session()
    provider = ParcelProvider(
        client,
        sync_redis.connect(settings),
        deliveries=functools.partial(parcel_client.deliveries, session=session),
        carrier_names=functools.partial(parcel_client.carrier_names, session=session),
    )
    asyncio.run(serve(provider, settings))


if __name__ == "__main__":
    main()
