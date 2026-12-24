"""The bin collection notice on a Norwegian or British board, read from the store (`v1:bins:<SHA1 of the address>`).

The store is fakeredis.
"""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest
from test_utils import TEST_DEVICE_ID

from countdown_api.models import NoticeBoardAddress
from countdown_renderer.notices.bins import (
    NORWAY_BINS,
    UK_BINS,
    NoStoredBinCollectionsError,
    StoredBinCollectionSource,
    bin_notices,
)
from countdown_renderer.notices.notice import Severity
from countdown_renderer.notices.notice_board_client import NoticeBoardClient, NoticeBoardSettings
from countdown_shared import i18n
from countdown_shared.store import keys
from countdown_shared.store.bins import BinCollection, StoredBinCollections, address_member
from countdown_shared.store.location import StoredLocation
from countdown_shared.tfl.models import Postcode

# Sunday 22 November 2026, at noon in Oslo.
NOW = datetime(2026, 11, 22, 11, 0, tzinfo=UTC)
ADDRESS = "Thorvald Meyers gate|10|0555|Oslo"
SHARD = "London Bridge Street|32|SE1 9SG|London"


def stored(*collections: tuple[str, list[date]], found: bool = True) -> StoredBinCollections:
    return StoredBinCollections(
        fetched_at=NOW,
        found=found,
        collections=[BinCollection(fraction=fraction, dates=dates) for fraction, dates in collections],
    )


OSLO = stored(
    ("paper", [date(2026, 11, 26), date(2026, 11, 27)]),
    ("residualWaste", [date(2026, 11, 23), date(2026, 11, 30)]),
)


# Paper and plastic, both recycling in the UK, tomorrow, and the refuse a week later.
SOUTHWARK = stored(
    ("paper", [date(2026, 11, 23)]),
    ("reusableMaterials", [date(2026, 11, 23)]),
    ("residualWaste", [date(2026, 11, 30)]),
)


@pytest.fixture
def oslo_screen():
    i18n.set_locale("en", "Europe/Oslo")
    yield
    i18n.set_locale("en", "Europe/London")


def test_the_next_collection_is_a_reminder_until_the_end_of_its_day(oslo_screen):
    [notice] = bin_notices(OSLO, NOW, NORWAY_BINS)
    assert (notice.source, notice.severity, notice.text) == ("Bins", Severity.REMINDER, "Tomorrow: Residual waste")
    assert notice.valid_until == datetime(2026, 11, 24, tzinfo=notice.valid_until.tzinfo)


def test_every_kind_of_waste_emptied_that_day_is_named_once(oslo_screen):
    same_day = stored(
        ("paper", [date(2026, 11, 22)]),
        ("residualWaste", [date(2026, 11, 22)]),
        ("residualWasteContainer", [date(2026, 11, 22)]),
        ("glassContainer", [date(2026, 11, 25)]),
    )
    [notice] = bin_notices(same_day, NOW, NORWAY_BINS)
    assert notice.text == "Today: Paper, Residual waste"


def test_a_kind_of_waste_the_messages_dont_know_is_other_waste(oslo_screen):
    [notice] = bin_notices(stored(("compost", [date(2026, 11, 23)])), NOW, NORWAY_BINS)
    assert notice.text == "Tomorrow: Other waste"


def test_it_is_worded_in_norwegian_on_a_norwegian_screen():
    i18n.set_locale("nb", "Europe/Oslo")
    try:
        [notice] = bin_notices(OSLO, NOW, NORWAY_BINS)
    finally:
        i18n.set_locale("en", "Europe/London")
    assert (notice.source, notice.text) == ("Avfall", "I morgen: Restavfall")


def test_past_days_are_skipped_and_a_week_ahead_is_too_far(oslo_screen):
    assert bin_notices(stored(("paper", [date(2026, 11, 21), date(2026, 11, 29)])), NOW, NORWAY_BINS) == []
    [notice] = bin_notices(stored(("paper", [date(2026, 11, 21), date(2026, 11, 28)])), NOW, NORWAY_BINS)
    assert notice.text.endswith(": Paper")


def test_a_british_board_words_the_waste_as_the_uk_does_each_word_once():
    tomorrow = date(2026, 11, 23)
    days = stored(
        ("paper", [tomorrow]),
        ("reusableMaterials", [tomorrow]),
        ("residualWaste", [tomorrow]),
        ("residualWasteContainer", [tomorrow]),
        ("bio", [tomorrow]),
        ("hedgeTreeTrimming", [date(2026, 11, 30)]),
    )
    [notice] = bin_notices(days, NOW, UK_BINS)
    assert (notice.source, notice.severity) == ("Bins", Severity.REMINDER)
    assert notice.text == "Tomorrow: Recycling, Refuse, Food waste"
    [norwegian] = bin_notices(days, NOW, NORWAY_BINS)
    assert norwegian.text == "Tomorrow: Paper, Plastic, Residual waste, Food waste"


def test_a_norwegian_board_shows_a_collection_six_days_ahead_and_a_british_one_from_the_day_before():
    def on(day: int) -> StoredBinCollections:
        return stored(("residualWaste", [date(2026, 11, day)]))

    [notice] = bin_notices(on(28), NOW, NORWAY_BINS)
    assert notice.text == "Sat 28 Nov: Residual waste"
    assert bin_notices(on(28), NOW, UK_BINS) == []
    assert bin_notices(on(24), NOW, UK_BINS) == []
    [tomorrow] = bin_notices(on(23), NOW, UK_BINS)
    [today] = bin_notices(on(22), NOW, UK_BINS)
    assert (tomorrow.text, today.text) == ("Tomorrow: Refuse", "Today: Refuse")


# Wednesday 1 July 2026, in summer time: midnight is at 23:00 UTC in London and at 22:00 UTC in Oslo.
JULY = stored(("residualWaste", [date(2026, 7, 1)]))


def test_a_british_board_s_day_turns_at_midnight_in_london():
    assert bin_notices(JULY, datetime(2026, 6, 29, 22, 59, tzinfo=UTC), UK_BINS) == []
    [tomorrow] = bin_notices(JULY, datetime(2026, 6, 29, 23, 0, tzinfo=UTC), UK_BINS)
    [still_tomorrow] = bin_notices(JULY, datetime(2026, 6, 30, 22, 59, tzinfo=UTC), UK_BINS)
    [today] = bin_notices(JULY, datetime(2026, 6, 30, 23, 0, tzinfo=UTC), UK_BINS)
    [still_today] = bin_notices(JULY, datetime(2026, 7, 1, 22, 59, tzinfo=UTC), UK_BINS)
    assert [n.text for n in (tomorrow, still_tomorrow, today, still_today)] == [
        "Tomorrow: Refuse",
        "Tomorrow: Refuse",
        "Today: Refuse",
        "Today: Refuse",
    ]
    assert bin_notices(JULY, datetime(2026, 7, 1, 23, 0, tzinfo=UTC), UK_BINS) == []
    assert today.valid_until == datetime(2026, 7, 2, tzinfo=ZoneInfo("Europe/London"))
    assert today.valid_until == datetime(2026, 7, 1, 23, 0, tzinfo=UTC)


def test_a_norwegian_board_s_day_still_turns_at_midnight_in_oslo(oslo_screen):
    [tomorrow] = bin_notices(JULY, datetime(2026, 6, 30, 21, 59, tzinfo=UTC), NORWAY_BINS)
    [today] = bin_notices(JULY, datetime(2026, 6, 30, 22, 0, tzinfo=UTC), NORWAY_BINS)
    assert (tomorrow.text, today.text) == ("Tomorrow: Residual waste", "Today: Residual waste")
    assert today.valid_until == datetime(2026, 7, 1, 22, 0, tzinfo=UTC)
    assert bin_notices(JULY, datetime(2026, 7, 1, 22, 0, tzinfo=UTC), NORWAY_BINS) == []


def test_an_address_binable_has_no_calendar_for_has_no_notice(oslo_screen):
    assert bin_notices(stored(found=False), NOW, NORWAY_BINS) == []


def test_the_source_reads_the_address_s_key(store, oslo_screen):
    source = StoredBinCollectionSource(ADDRESS, NORWAY_BINS)
    with pytest.raises(NoStoredBinCollectionsError):
        source.fetch(NOW)
    store.set(keys.bins(ADDRESS), OSLO.model_dump_json())
    [notice] = source.fetch(NOW)
    assert notice.text == "Tomorrow: Residual waste"


def test_a_british_source_reads_its_address_s_key_and_words_it_as_the_uk_does(store):
    source = StoredBinCollectionSource(SHARD, UK_BINS)
    with pytest.raises(NoStoredBinCollectionsError):
        source.fetch(NOW)
    store.set(keys.bins(SHARD), SOUTHWARK.model_dump_json())
    [notice] = source.fetch(NOW)
    assert notice.text == "Tomorrow: Recycling"


def test_a_member_is_the_address_and_the_board_s_postcode():
    address = NoticeBoardAddress(street="Thorvald Meyers gate", house_number="10", city="Oslo")
    assert address_member(address, "0555") == ADDRESS


def placed_board(store, place: Postcode, country: str, address: str | None = None) -> NoticeBoardClient:
    """Return `country`'s board at `place`, which the store knows, with its place's sources added."""
    store.set(
        keys.location(place.postcode),
        StoredLocation(fetched_at=NOW, postcode=place.postcode, found=True, location=place).model_dump_json(),
    )
    client = NoticeBoardClient(TEST_DEVICE_ID, NoticeBoardSettings(place.postcode, country, address=address))
    client._ensure_location(NOW)
    return client


def source_names(client: NoticeBoardClient) -> list[str]:
    return [type(source).__name__ for source in client.sources]


def test_a_norwegian_board_with_an_address_reads_its_bin_collections(store):
    place = Postcode(postcode="0555", latitude=59.92, longitude=10.76, country="Norway", admin_district="Oslo")
    client = placed_board(store, place, "NO", ADDRESS)
    assert type(client.sources[-1]).__name__ == "StoredBinCollectionSource"
    assert (client.sources[-1].address, client.sources[-1].country) == (ADDRESS, NORWAY_BINS)
    assert "StoredBinCollectionSource" not in source_names(placed_board(store, place, "NO"))


LONDON_BRIDGE = Postcode(
    postcode="SE1 9SG", latitude=51.5045, longitude=-0.0865, country="England", admin_district="Southwark"
)


def test_a_british_board_with_an_address_reads_its_bin_collections_as_the_uk_shows_them(store):
    client = placed_board(store, LONDON_BRIDGE, "GB", SHARD)
    assert source_names(client)[-1] == "StoredBinCollectionSource"
    assert (client.sources[-1].address, client.sources[-1].country) == (SHARD, UK_BINS)


def test_a_british_board_without_an_address_has_the_sources_it_had(store):
    assert source_names(placed_board(store, LONDON_BRIDGE, "GB")) == [
        "ClockChangeSource",
        "StoredBankHolidaySource",
        "StoredMetOfficeWarningsSource",
        "StoredFloodWarningsSource",
        "StoredTflRoadSource",
    ]


def test_a_us_board_reads_no_bin_collections_even_with_an_address(store):
    times_square = Postcode(
        postcode="10036", latitude=40.756, longitude=-73.986, country="United States", admin_district="New York City"
    )
    client = placed_board(store, times_square, "US", "Broadway|1475|10036|New York")
    assert source_names(client) == ["ClockChangeSource"]
