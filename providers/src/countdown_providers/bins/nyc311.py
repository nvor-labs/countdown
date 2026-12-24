"""New York's 311 calendar: the days the city suspends its bin collections on (Christmas Day, say).

Binable's New York calendars are the plain weekly pattern, holidays included, so the bins provider (main.py) asks 311
about each address's days just ahead and leaves out the ones it says are suspended. The calendar is the 311 website's
own (GET /home-cal/?today=MM/DD/YYYY, no key, JSON served as text/html), not a documented API: it may change or go, so
only its "Collections" entry saying "SUSPENDED" for the day asked about counts. A delayed collection still happens,
and a day 311 can't be asked about, or answers anything else for, is kept as Binable had it.

A day is asked about once and the answer (or that there was none) kept a few hours, for every New York address and
every batch of a cycle. Only the date goes to 311, never an address.

Synchronous (requests): main.py calls it from the provider's worker thread.
"""

import logging
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from countdown_shared.core.http_session import DEFAULT_TIMEOUT
from countdown_shared.core.log_format import error_reason

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    import requests

logger = logging.getLogger(__name__)

CALENDAR_URL = "https://portal.311.nyc.gov/home-cal/"
DATE_FORMAT = "%m/%d/%Y"
NEW_YORK_TIME = ZoneInfo("America/New_York")
# Today and the next three days: a US board shows today's and tomorrow's collection, from a value kept 36 hours.
DAYS_AHEAD = 4
# How long a day's answer is kept: longer than a cycle's batches take, well within its interval.
KEPT = timedelta(hours=3)


def collections_suspended(session: requests.Session, day: date) -> bool:
    """Ask 311 whether the city's collections are suspended on `day`.

    Raises if 311 can't be asked, or answers with something other than its calendar for `day`.
    """
    response = session.get(f"{CALENDAR_URL}?today={day.strftime(DATE_FORMAT)}", timeout=DEFAULT_TIMEOUT)
    response.raise_for_status()
    answer = response.json()
    if datetime.strptime(answer["date"], DATE_FORMAT).date() != day:  # noqa: DTZ007 -- a date, read as one
        msg = "311's calendar answered about another day"
        raise ValueError(msg)
    return any(
        entry.get("CalendarName") == "Collections" and entry.get("CalendarDetailStatus") == "SUSPENDED"
        for entry in answer["results"]
    )


class CollectionsCalendar:
    """The days just ahead on which 311 says New York's collections are suspended, each asked about once per KEPT."""

    def __init__(self, session: requests.Session, now: Callable[[], datetime]) -> None:
        """Ask 311 through `session`; `now` says which days are ahead, and how old an answer is."""
        self.session = session
        self.now = now
        # When each day was asked about, and whether 311 said its collections are suspended.
        self.answers: dict[date, tuple[datetime, bool]] = {}

    def suspended(self, days: Iterable[date]) -> set[date]:
        """Return those of `days`, among New York's today and the next three, that 311 says are suspended."""
        now = self.now()
        today = now.astimezone(NEW_YORK_TIME).date()
        ahead = {today + timedelta(days=n) for n in range(DAYS_AHEAD)}
        self.answers = {day: answer for day, answer in self.answers.items() if now - answer[0] < KEPT}
        wanted = ahead.intersection(days)
        for day in sorted(wanted - self.answers.keys()):
            self.answers[day] = (now, self._ask(day))
        return {day for day in wanted if self.answers[day][1]}

    def _ask(self, day: date) -> bool:
        try:
            suspended = collections_suspended(self.session, day)
        except Exception as e:  # noqa: BLE001 -- whatever 311 does, the day is kept
            logger.warning("Couldn't ask NYC 311 whether collections are suspended: %s", error_reason(e))
            return False
        if suspended:
            logger.info("NYC 311 says collections are suspended on %s", day)
        return suspended
