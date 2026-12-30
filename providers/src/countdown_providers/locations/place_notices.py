"""What the providers of notices about a place share: they ask their API about where the subscribed postcodes are."""

import asyncio
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from pydantic import BaseModel

from countdown_providers.base import SessionProvider, utc_now
from countdown_shared.notices.location import FULL_POSTCODE
from countdown_shared.store import keys

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    import requests

    from countdown_providers.locations.reader import LocationReader
    from countdown_shared.tfl.models import Postcode


class PlaceNoticesProvider[T: BaseModel](SessionProvider, ABC):
    """A provider of the notices at each subscribed postcode of the country it covers."""

    name = keys.POSTCODE
    # A cycle as soon as provider-locations places a new postcode (or moves one), not at the next tick.
    wakes_on = (keys.LOCATION_CHANGED,)
    # What a postcode that can't be placed goes without, for the log (LocationReader.places).
    notices: str

    def __init__(
        self, session: requests.Session, locations: LocationReader, now: Callable[[], datetime] = utc_now
    ) -> None:
        """Ask the API through `session`, and the store where each postcode is through `locations`.

        `now` stamps fetched_at (a parameter for the tests).
        """
        super().__init__(session, now)
        self.locations = locations

    @abstractmethod
    def covers(self, item_id: str) -> bool:
        """Whether the postcode is in the API's country."""

    async def fetch(self, ids: list[str]) -> dict[str, T]:
        """Fetch the notices at each postcode covered, leaving out (and logging) any that can't be placed or fetched."""
        covered = [postcode for postcode in ids if self.covers(postcode)]
        places = await self.locations.places(covered, notices=self.notices)
        if not places:
            return {}
        # One thread for the whole batch, one request after another: a requests session isn't shared across threads.
        return await asyncio.to_thread(self._fetch_places, places)

    @abstractmethod
    def _fetch_places(self, places: dict[str, Postcode]) -> dict[str, T]:
        """Fetch the notices at each of `places` (by postcode), in a worker thread, leaving out any that fail."""


class UkPlaceNoticesProvider[T: BaseModel](PlaceNoticesProvider[T], ABC):
    """A provider of the notices at each subscribed UK postcode."""

    def covers(self, item_id: str) -> bool:
        """Whether it's a UK postcode: the API has nothing for any other."""
        return FULL_POSTCODE.fullmatch(item_id) is not None
