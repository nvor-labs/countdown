"""The glow provider: each Glow device's energy readings, fetched from Glowmarkt, written to `v1:energy:<device id>`.

Moved here from countdown-server's glow-provider (broker/providers/glow.py), writing the same keys, values and TTL: a
screen can't tell which wrote them. Each value is Glowmarkt's own answers in a thin wrapper, the store contract's
StoredEnergy (`hourly`, `daily` and `monthly` kept whole, as countdown-server stored them, where countdown_shared's
model of them reads only their `data`).

The devices are the runner's, from `v1:sub:glow` (the screens showing energy whose owner saved a Glowmarkt password),
and their accounts, the passwords decrypted, come from the broker's internal API (/internal/providers/glow/targets),
asked once a cycle: every subscribed id is one batch (batch_size). Only a device both name is fetched.

The Glowmarkt sign-ins are kept between cycles, so a token is reused until Glowmarkt refuses it, and forgotten (their
sessions closed) when the device is unsubscribed, its account goes or its username or password changes. The runner
doesn't call fetch() while nothing is subscribed, so a provider that hasn't fetched for IDLE_SIGN_OUT_S forgets them all
when the runner next asks for interval_s. A cycle the runner starts early, on `v1:sub:changed` (any
config saved), only fetches the accounts new or changed since the last tick of the interval, as countdown-server's did:
the runner doesn't say why a cycle runs, so the provider goes by its own clock. A device that fails is logged and left
out (its key expires if it keeps failing). A cycle the internal API can't answer (the broker restarting, say) is
skipped whole: what's in Redis stays, and so do the sign-ins.

Its HTTP calls are synchronous (requests), so each cycle runs in a worker thread (asyncio.to_thread), like the other
providers'. Nothing logged has a username, password, token, reading or URL (a Glowmarkt one names the meter's
resource, an internal API one the device): a failure is logged by its reason (log_format.error_reason), or, for the
internal API, by InternalApiError's own text, which has only the method and status.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import field_serializer

from countdown_api import internal
from countdown_api.models import StoredEnergy
from countdown_providers.base import BaseProvider
from countdown_providers.broker import InternalApiError
from countdown_providers.config import Settings
from countdown_providers.glow.glowmarkt import (
    DAILY,
    HOURLY,
    MONTHLY,
    PERIODS,
    GlowmarktAccount,
    local_now,
    utc_offset_param,
    window_start,
)
from countdown_providers.runner import serve
from countdown_shared.core.log_format import configure_logging, error_reason, without_text
from countdown_shared.store import keys

if TYPE_CHECKING:
    from collections.abc import Callable

    from countdown_providers.broker import InternalClient

logger = logging.getLogger(__name__)

# The renderer's default zone when its config has none (the countdown-api contract's).
DEFAULT_ZONE = "Europe/London"
# The internal API's list of the accounts to fetch with (the store contract's listGlowTargets).
TARGETS_PATH = internal.LIST_GLOW_TARGETS.path()
# Glowmarkt has a new half-hour's reading at most every 30 minutes (DCC data often lags by hours): every 15 minutes
# keeps the open hour's bar within a quarter of an hour, at three readings requests per device.
INTERVAL_S = 15 * 60
# How long without a fetch (nothing subscribed) before every sign-in is forgotten: two missed ticks.
IDLE_SIGN_OUT_S = 2 * INTERVAL_S
# How early a cycle may start before a tick and still be that tick's, not a nudge's: the runner sleeps until the tick,
# and a sleep can end a moment early. A nudge this close to a tick fetches everything, which is harmless.
TICK_SLACK_S = 5.0


class StoredGlowEnergy(StoredEnergy):
    """The contract's StoredEnergy, its `fetched_at` written as countdown-server wrote it: `...+00:00`, not `...Z`."""

    @field_serializer("fetched_at")
    def _isoformat(self, fetched_at: datetime) -> str:
        return fetched_at.isoformat()


@dataclass(frozen=True)
class Account:
    """A device's Glowmarkt account, decrypted, and the time zone its screen goes by."""

    device_id: str
    username: str
    password: str
    zone: str


def accounts(client: InternalClient) -> list[Account]:
    """Return the devices showing energy whose owner has a usable Glowmarkt account, from the broker's internal API.

    Raises InternalApiError if the broker can't answer, or answers with something that isn't a list of accounts.
    """
    answer = client.get_json(TARGETS_PATH)
    try:
        return [Account(t["device_id"], t["username"], t["password"], t["timezone"]) for t in answer["targets"]]
    except KeyError, TypeError:
        # Not the error's text, which could quote what was answered.
        msg = "Internal API: GET answered accounts of the wrong shape"
        raise InternalApiError(msg) from None


def stored_value(account: Account, glow: GlowmarktAccount, now: datetime) -> StoredGlowEnergy:
    """Fetch the device's three pages of readings, as of `now`, and return what's stored for it.

    Each page's window is the renderer's (GlowClient._page_config), in the screen's zone at today's offset, from the
    start of its first bucket to now, so the renderer can cut any page from it when it draws.
    """
    try:
        zone = ZoneInfo(account.zone)
    except ZoneInfoNotFoundError, ValueError:
        zone = ZoneInfo(DEFAULT_ZONE)
    local = local_now(zone, now)
    answers = {period: glow.readings(period, window_start(period, local), local) for period in PERIODS}
    return StoredGlowEnergy(
        fetched_at=now.astimezone(UTC),
        device_id=account.device_id,
        offset=utc_offset_param(local),
        resource_id=glow.electricity_resource_id(),
        hourly=answers[HOURLY],
        daily=answers[DAILY],
        monthly=answers[MONTHLY],
    )


class GlowProvider(BaseProvider):
    """Every subscribed Glow device's electricity readings, from Glowmarkt, with the accounts the broker has."""

    id = "glow"
    name = keys.GLOW
    # About a day (the store contract's): Glowmarkt failing for hours changes nothing on the screens, while after a day
    # without a fetch the key is gone and the energy panel says it's not available. The renderers keep no copy, so
    # this is the only expiry.
    ttl_s = keys.ENERGY_TTL_S
    # Every id in one batch, so the accounts are asked for once a cycle.
    batch_size = 1_000_000

    def __init__(
        self,
        client: InternalClient,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        new_account: Callable[[str, str], GlowmarktAccount] = GlowmarktAccount,
    ) -> None:
        """Ask the broker's internal API through `client` (this provider's own: its session isn't shared).

        `now` dates the data and tells a tick from a nudge, and `new_account` signs in to Glowmarkt (for the tests).
        """
        super().__init__()
        self.client = client
        self.now = now
        self.new_account = new_account
        # Kept between cycles, so a token is reused until Glowmarkt refuses it. By device id.
        self._glow: dict[str, GlowmarktAccount] = {}
        # The accounts written since the last tick, which a nudged cycle needn't fetch again, and that tick's number.
        self._written: set[Account] = set()
        self._tick: int | None = None
        # When fetch() last ran: the runner doesn't call it while nothing is subscribed.
        self._fetched_at: datetime | None = None

    @property
    def interval_s(self) -> int:
        """Return INTERVAL_S, first forgetting every sign-in if nothing has been fetched for IDLE_SIGN_OUT_S.

        The runner asks before each wait, whether or not the cycle had anything subscribed to fetch.
        """
        idle = self._fetched_at is not None and (self.now() - self._fetched_at).total_seconds() > IDLE_SIGN_OUT_S
        if idle and self._glow:
            self._sign_out(set(self._glow))
            self._written.clear()
        return INTERVAL_S

    def output_key(self, item_id: str) -> str:
        """Write to `v1:energy:<device id>`."""
        return keys.energy(item_id)

    async def fetch(self, ids: list[str]) -> dict[str, StoredGlowEnergy]:
        """Fetch the readings of the devices in `ids` with an account; leave out (and log) any that fail."""
        if not ids:
            return {}
        # One thread for the batch, one device after another: the requests sessions aren't shared across threads.
        return await asyncio.to_thread(self._fetch_blocking, ids)

    def _fetch_blocking(self, ids: list[str]) -> dict[str, StoredGlowEnergy]:
        self._fetched_at = self.now()
        tick = int((self._fetched_at.timestamp() + TICK_SLACK_S) // INTERVAL_S)
        if tick != self._tick:
            # A tick, not a nudge: every account is fetched again.
            self._written.clear()
            self._tick = tick
        try:
            known = accounts(self.client)
        except InternalApiError as e:
            # Before the sign-ins and what's written are pruned below: a broker restarting forgets nothing, and the keys
            # in Redis stay until their TTL. The error's text has only the method and status.
            logger.warning("Couldn't read the Glowmarkt accounts (%s); trying again next cycle", e)
            return {}
        wanted = set(ids)
        # Forget devices that are gone or unsubscribed, and accounts whose credentials changed. Every subscribed id is
        # in this one batch (batch_size).
        current = {a.device_id for a in known if a.device_id in wanted and self._is_current(a)}
        self._sign_out(set(self._glow) - current)
        self._written &= set(known)

        results: dict[str, StoredGlowEnergy] = {}
        for account in known:
            if account.device_id not in wanted or account in self._written:
                continue
            glow = self._glow.get(account.device_id)
            if glow is None:
                glow = self._glow[account.device_id] = self.new_account(account.username, account.password)
                self.calls.watch(glow.session)
            try:
                results[account.device_id] = stored_value(account, glow, self.now())
            except Exception as e:  # one device's failure, whatever it is, mustn't stop the others
                logger.warning(  # the traceback, without the text (see the module docstring)
                    "Couldn't fetch a Glow device's energy readings: %s", error_reason(e), exc_info=without_text(e)
                )
                continue
            self._written.add(account)
        logger.info("Fetched the energy of %d of %d devices", len(results), len(ids))
        return results

    def _sign_out(self, device_ids: set[str]) -> None:
        for device_id in device_ids:
            self._glow.pop(device_id).close()

    def _is_current(self, account: Account) -> bool:
        glow = self._glow.get(account.device_id)
        return glow is not None and (glow.username, glow.password) == (account.username, account.password)


def main() -> None:
    """Run the `countdown-provider-glow` console script."""
    configure_logging()
    settings = Settings.from_env()
    client = settings.broker()
    if not client.has_token:
        logger.warning("No INTERNAL_API_TOKEN: the Glowmarkt accounts can't be read, so no energy is written")
    asyncio.run(serve(GlowProvider(client), settings))


if __name__ == "__main__":
    main()
