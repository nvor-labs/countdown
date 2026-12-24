"""The notice board's bin collection notice, for a Norwegian or British board with its household's address set.

The bins provider stores each address's collection days, from Binable, under v1:bins:<SHA1 of the address>; this
reads them and shows the next collection day, and what's emptied then: in the week before it on a Norwegian board,
from the day before it on a British one. Worded from countdown-api's messages (notices.messages), each kind of waste
in the words of its board's country.
"""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING, override

from countdown_renderer.notices.calendar import UK_TIME, when
from countdown_renderer.notices.messages import say
from countdown_renderer.notices.norway import NORWAY_TIME
from countdown_renderer.notices.notice import Notice, NoticeSource, Severity
from countdown_shared.store import keys, reader
from countdown_shared.store.bins import StoredBinCollections

if TYPE_CHECKING:
    from collections.abc import Callable
    from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class CountryBins:
    """How a country's board shows its bin collections."""

    # Whose day "today" is, and in which the collection day ends.
    zone: ZoneInfo
    # How far ahead a collection is shown.
    ahead: timedelta
    # The country's word for a kind of waste, by Binable's key for it.
    name: Callable[[str], str]


# The week before a collection, so it's there for the evening the bins go out.
NORWAY_BINS = CountryBins(NORWAY_TIME, timedelta(days=7), lambda f: say("notice.bins.fraction", fraction=f))
# Today's and tomorrow's only: the UK's collections are weekly, so a week ahead would never leave the board.
UK_BINS = CountryBins(UK_TIME, timedelta(days=2), lambda f: say("notice.bins.fraction_gb", fraction=f))


class NoStoredBinCollectionsError(reader.NoStoredDataError):
    """The store has no collection days for the address: the bins provider is down, or hasn't fetched them yet."""


class StoredBinCollectionSource(NoticeSource):
    """The household's next bin collection day, and the kinds of waste emptied then, from the store."""

    name = "Bin collection"

    def __init__(self, address: str, country: CountryBins) -> None:
        """Read `address`'s days (its v1:sub:address member), shown as `country`'s boards show them."""
        self.address = address
        self.country = country

    @override
    def fetch(self, now: datetime) -> list[Notice]:
        """Read the days; raises NoStoredBinCollectionsError if the store has none, so the board leaves them out.

        Raises StoreNotConfiguredError for a renderer without a store, and whatever Redis raises if it can't be read.
        """
        stored = reader.read(reader.require_store(), keys.bins(self.address), StoredBinCollections)
        if stored is None:
            # Not the key: it's the address's hash, but the logs needn't have even that.
            msg = "No bin collection days in the store for the board's address"
            raise NoStoredBinCollectionsError(msg)
        return bin_notices(stored, now, self.country)


def bin_notices(stored: StoredBinCollections, now: datetime, country: CountryBins) -> list[Notice]:
    """Return the notice for the next collection day in `stored` while `country`'s boards show it, else none."""
    today = now.astimezone(country.zone).date()
    upcoming = {
        collection.fraction: min(day for day in collection.dates if day >= today)
        for collection in stored.collections
        if any(day >= today for day in collection.dates)
    }
    if not upcoming:
        return []
    day = min(upcoming.values())
    if day - today >= country.ahead:
        return []
    # In Binable's order, each word once: several kinds of waste are worded alike.
    names = list(dict.fromkeys(country.name(f) for f, d in upcoming.items() if d == day))
    ends = datetime.combine(day + timedelta(days=1), time(), tzinfo=country.zone)
    text = say("notice.bins.text", when=when(day, today), fractions=", ".join(names))
    return [Notice(say("notice.bins.tag"), Severity.REMINDER, text, ends)]
