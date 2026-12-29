"""The bins provider against mocked Binable and NYC 311 (responses) and fakeredis: what it asks, and what it stores.

fixtures/binable_oslo.json is Binable's answer for an Oslo address, each kind of waste at the top level.
fixtures/binable_new_york.json and binable_london.json are written by hand in the shape of its answers there, for two
public landmarks' addresses, each kind of waste both under `collections` and at the top level.
fixtures/nyc311_christmas_day.json and nyc311_ordinary_day.json are 311's calendar answers for 25 and 9 December 2026.
"""

import asyncio
import copy
import json
import logging
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import fakeredis
import pytest
import requests
import responses

from countdown_providers.bins.main import BINABLE_URL, BinsProvider, collections, country, parse_member
from countdown_providers.bins.nyc311 import CALENDAR_URL, KEPT
from countdown_providers.runner import ProviderRunner
from countdown_shared.store import keys
from countdown_shared.store.bins import BinCollection, StoredBinCollections

FIXTURES = Path(__file__).parent / "fixtures"
ANSWER = json.loads((FIXTURES / "binable_oslo.json").read_text(encoding="utf-8"))
NEW_YORK_ANSWER = json.loads((FIXTURES / "binable_new_york.json").read_text(encoding="utf-8"))
LONDON_ANSWER = json.loads((FIXTURES / "binable_london.json").read_text(encoding="utf-8"))
CHRISTMAS_DAY_CALENDAR = json.loads((FIXTURES / "nyc311_christmas_day.json").read_text(encoding="utf-8"))
ORDINARY_DAY_CALENDAR = json.loads((FIXTURES / "nyc311_ordinary_day.json").read_text(encoding="utf-8"))
NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
OSLO = "Thorvald Meyers gate|10|0555|Oslo"
OTHER = "Sognsveien|80|0855|Oslo"
# The Empire State Building and the Shard.
NEW_YORK = "5 AVE|350|10118|New York"
LONDON = "London Bridge Street|32|SE1 9SG|London"
# Grand Central Terminal, the New York Public Library, Carnegie Hall, the Flatiron Building and the Met.
MORE_OF_NEW_YORK = [
    "E 42 ST|89|10017|New York",
    "5 AVE|476|10018|New York",
    "7 AVE|881|10019|New York",
    "5 AVE|175|10010|New York",
    "5 AVE|1000|10028|New York",
]
# Los Angeles City Hall.
LOS_ANGELES = "N Spring St|200|90012|Los Angeles"

# Seven in the morning in New York on Christmas Eve 2026, a Thursday: 311 is asked about the days to the 27th.
CHRISTMAS_EVE = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
CHRISTMAS_DAY = date(2026, 12, 25)
BOXING_DAY = date(2026, 12, 26)
# Binable's New York answer over Christmas: the weekly pattern, Christmas Day and New Year's Day included.
CHRISTMAS_ANSWER = {
    "provider": NEW_YORK_ANSWER["provider"],
    "collections": {
        "paper": {"dates": ["2026-12-25", "2027-01-01"]},
        "bio": {"dates": ["2026-12-25"]},
        "residualWaste": {"dates": ["2026-12-25", "2026-12-26", "2026-12-28", "2027-01-01"]},
    },
}
CHRISTMAS_DAYS = [
    BinCollection(fraction="paper", dates=[CHRISTMAS_DAY, date(2027, 1, 1)]),
    BinCollection(fraction="bio", dates=[CHRISTMAS_DAY]),
    BinCollection(fraction="residualWaste", dates=[CHRISTMAS_DAY, BOXING_DAY, date(2026, 12, 28), date(2027, 1, 1)]),
]


def provider(api_key: str | None = "test-key", now: datetime = NOW) -> BinsProvider:
    return BinsProvider(requests.Session(), api_key, now=lambda: now)


def fetch(bins: BinsProvider, ids: list[str]) -> dict[str, StoredBinCollections]:
    return asyncio.run(bins.fetch(ids))


def calendar_url(day: date) -> str:
    return f"{CALENDAR_URL}?today={day:%m/%d/%Y}"


def calendar(day: date, status: str, recorded: dict = ORDINARY_DAY_CALENDAR) -> dict:
    """Return the `recorded` 311 answer as if for `day`, its Collections entry saying `status`."""
    answer = copy.deepcopy(recorded)
    answer["date"] = f"{day:%m/%d/%Y}"
    for entry in answer["results"]:
        if entry["CalendarName"] == "Collections":
            entry["CalendarDetailStatus"] = status
    return answer


def asked_of_311() -> list[str]:
    urls = [str(call.request.url) for call in responses.calls]
    return [url for url in urls if url.startswith(CALENDAR_URL)]


@pytest.mark.parametrize(
    ("member", "fields"),
    [
        (OSLO, {"street": "Thorvald Meyers gate", "houseNumber": "10", "zip": "0555", "city": "Oslo", "country": "NO"}),
        ("Storgata|12B|0184|Oslo", {"street": "Storgata", "houseNumber": "12B", "zip": "0184", "city": "Oslo"}),
        (NEW_YORK, {"street": "5 AVE", "houseNumber": "350", "zip": "10118", "city": "New York", "country": "US"}),
        (LONDON, {"street": "London Bridge Street", "houseNumber": "32", "zip": "SE1 9SG", "country": "GB"}),
        ("Storgata|12|0184", None),
        ("Storgata||0184|Oslo", None),
    ],
)
def test_a_member_is_binables_address_fields(member, fields):
    parsed = parse_member(member)
    if fields is None:
        assert parsed is None
    else:
        assert fields.items() <= parsed.items()


@pytest.mark.parametrize(
    ("postcode", "asked_in"),
    [("0555", "NO"), ("10118", "US"), ("SE1 9SG", "GB"), ("SW1A 1AA", "GB"), ("N1 9GU", "GB")],
)
def test_the_country_follows_the_postcode(postcode, asked_in):
    assert country(postcode) == asked_in


@responses.activate
def test_an_address_is_asked_for_with_the_key_and_its_days_ahead_are_stored():
    responses.post(BINABLE_URL, json=ANSWER)
    [stored] = fetch(provider(), [OSLO]).values()
    request = responses.calls[0].request
    assert request.headers["Authorization"] == "ApiKey test-key"
    assert json.loads(request.body)["street"] == "Thorvald Meyers gate"
    assert stored.found
    assert stored.provider == ANSWER["provider"]["name"]
    assert [(c.fraction, c.dates[0]) for c in stored.collections] == [
        ("paper", date(2026, 11, 26)),
        ("residualWaste", date(2026, 11, 23)),
    ]


@pytest.mark.parametrize(
    ("member", "asked_in", "answer", "stored"),
    [
        (
            NEW_YORK,
            "US",
            NEW_YORK_ANSWER,
            StoredBinCollections(
                fetched_at=NOW,
                found=True,
                provider="NYC Department of Sanitation",
                collections=[
                    BinCollection(fraction="paper", dates=[date(2026, 11, 27), date(2026, 12, 4)]),
                    BinCollection(fraction="bio", dates=[date(2026, 11, 27), date(2026, 12, 4)]),
                    BinCollection(
                        fraction="residualWaste", dates=[date(2026, 11, 23), date(2026, 11, 25), date(2026, 11, 27)]
                    ),
                    BinCollection(fraction="reusableMaterials", dates=[date(2026, 11, 27), date(2026, 12, 4)]),
                ],
            ),
        ),
        (
            LONDON,
            "GB",
            LONDON_ANSWER,
            StoredBinCollections(
                fetched_at=NOW,
                found=True,
                provider="London Borough of Southwark",
                collections=[
                    BinCollection(fraction="paper", dates=[date(2026, 11, 24), date(2026, 12, 1)]),
                    BinCollection(fraction="bio", dates=[date(2026, 11, 24), date(2026, 12, 1)]),
                    BinCollection(fraction="residualWaste", dates=[date(2026, 12, 1), date(2026, 12, 15)]),
                    BinCollection(fraction="reusableMaterials", dates=[date(2026, 11, 24), date(2026, 12, 8)]),
                ],
            ),
        ),
    ],
    ids=["new-york", "london"],
)
@responses.activate
def test_a_us_or_uk_address_is_asked_for_in_its_country_and_its_days_are_stored(member, asked_in, answer, stored):
    responses.post(BINABLE_URL, json=answer)
    # New York's days among the next four, which 311 is asked about.
    for day in (date(2026, 11, 23), date(2026, 11, 25)):
        responses.get(calendar_url(day), json=calendar(day, ""))
    assert fetch(provider(), [member]) == {member: stored}
    assert json.loads(responses.calls[0].request.body)["country"] == asked_in


@responses.activate
def test_without_a_key_binable_is_asked_anonymously():
    responses.post(BINABLE_URL, json=ANSWER)
    fetch(provider(None), [OSLO])
    assert "Authorization" not in responses.calls[0].request.headers


def test_the_nested_shape_is_read_too_and_past_days_are_dropped():
    answer = {
        "typeMap": {"paper": "Papiermüll"},
        "collections": {
            "paper": {"dates": ["2026-11-20", "2026-11-27"]},
            "bio": {"dates": ["2026-11-01"]},
        },
    }
    assert [(c.fraction, c.dates) for c in collections(answer, date(2026, 11, 22))] == [("paper", [date(2026, 11, 27)])]


@pytest.mark.parametrize("status", [400, 404])
@responses.activate
def test_an_address_binable_has_no_calendar_for_is_stored_as_not_found(status):
    responses.post(BINABLE_URL, status=status, json={"error": f"Provider found, but no result for: {OTHER}"})
    stored = fetch(provider(), [OTHER])[OTHER]
    assert (stored.found, stored.collections) == (False, [])


@responses.activate
def test_after_a_429_the_rest_wait_for_the_next_cycle(caplog):
    responses.post(BINABLE_URL, status=429, json={"error": "To many requests / Rate Limiter"})
    with caplog.at_level(logging.WARNING):
        assert fetch(provider(), [OSLO, OTHER]) == {}
    assert len(responses.calls) == 1
    assert "2 addresses wait" in caplog.text


@responses.activate
def test_after_a_429_the_cycles_later_batches_wait_too(caplog):
    clock = [NOW]
    bins = BinsProvider(requests.Session(), "test-key", now=lambda: clock[0])
    responses.post(BINABLE_URL, status=429)
    assert fetch(bins, [OSLO]) == {}

    clock[0] = NOW + timedelta(minutes=1)
    with caplog.at_level(logging.WARNING):
        assert fetch(bins, [OTHER]) == {}
    assert len(responses.calls) == 1
    assert "1 addresses wait" in caplog.text

    # The next cycle asks again.
    responses.post(BINABLE_URL, json=ANSWER)
    clock[0] = NOW + timedelta(seconds=bins.interval_s)
    assert list(fetch(bins, [OTHER])) == [OTHER]


@responses.activate
def test_a_429_is_backing_off_for_the_hour_it_waits():
    bins = provider()
    bins.calls.watch(bins.session)
    responses.post(BINABLE_URL, status=429)

    fetch(bins, [OSLO])

    assert bins.calls.end_run(NOW, NOW + timedelta(hours=12)) == ("backing_off", NOW + timedelta(hours=1))
    assert bins.calls.counts().throttled == 1


@responses.activate
def test_a_failed_address_is_left_out_and_no_address_is_logged(caplog):
    responses.post(BINABLE_URL, status=500, json={"error": f"Something about {OSLO}"})
    responses.post(BINABLE_URL, json=ANSWER)
    with caplog.at_level(logging.DEBUG):
        results = fetch(provider(), [OSLO, OTHER])
    assert list(results) == [OTHER]
    for text in ("Thorvald", "Sognsveien", "0555", "0855"):
        assert text not in caplog.text


@responses.activate
def test_a_day_new_york_suspends_collections_on_is_left_out_of_every_kind_of_waste(caplog):
    responses.post(BINABLE_URL, json=CHRISTMAS_ANSWER)
    # As 311 serves it: JSON, called text/html.
    responses.get(
        calendar_url(CHRISTMAS_DAY), body=json.dumps(CHRISTMAS_DAY_CALENDAR), content_type="text/html; charset=utf-8"
    )
    responses.get(calendar_url(BOXING_DAY), json=calendar(BOXING_DAY, ""))
    with caplog.at_level(logging.DEBUG):
        stored = fetch(provider(now=CHRISTMAS_EVE), [NEW_YORK])[NEW_YORK]
    assert stored.found
    # Compost had no other day; New Year's Day is too far ahead to ask about yet.
    assert stored.collections == [
        BinCollection(fraction="paper", dates=[date(2027, 1, 1)]),
        BinCollection(fraction="residualWaste", dates=[BOXING_DAY, date(2026, 12, 28), date(2027, 1, 1)]),
    ]
    assert asked_of_311() == [calendar_url(CHRISTMAS_DAY), calendar_url(BOXING_DAY)]
    for text in ("5 AVE", "10118"):
        assert text not in caplog.text


@pytest.mark.parametrize(
    "answer",
    [
        calendar(CHRISTMAS_DAY, "DELAYED", CHRISTMAS_DAY_CALENDAR),
        calendar(CHRISTMAS_DAY, "NO INFORMATION", CHRISTMAS_DAY_CALENDAR),
        calendar(CHRISTMAS_DAY, "ON SCHEDULE", CHRISTMAS_DAY_CALENDAR),
        calendar(CHRISTMAS_DAY, ""),
        {**CHRISTMAS_DAY_CALENDAR, "results": [e for e in CHRISTMAS_DAY_CALENDAR["results"] if "Parking" in str(e)]},
    ],
    ids=["delayed", "no-information", "another-status", "ordinary", "no-collections-entry"],
)
@responses.activate
def test_a_day_new_york_doesnt_suspend_collections_on_is_kept(answer):
    responses.post(BINABLE_URL, json=CHRISTMAS_ANSWER)
    responses.get(calendar_url(CHRISTMAS_DAY), json=answer)
    responses.get(calendar_url(BOXING_DAY), json=calendar(BOXING_DAY, ""))
    assert fetch(provider(now=CHRISTMAS_EVE), [NEW_YORK])[NEW_YORK].collections == CHRISTMAS_DAYS


@responses.activate
def test_an_ordinary_day_is_kept():
    wednesday = date(2026, 12, 9)
    responses.post(BINABLE_URL, json={**CHRISTMAS_ANSWER, "collections": {"paper": {"dates": ["2026-12-09"]}}})
    responses.get(calendar_url(wednesday), json=ORDINARY_DAY_CALENDAR)
    stored = fetch(provider(now=datetime(2026, 12, 8, 12, 0, tzinfo=UTC)), [NEW_YORK])[NEW_YORK]
    assert stored.collections == [BinCollection(fraction="paper", dates=[wednesday])]
    assert asked_of_311() == [calendar_url(wednesday)]


@responses.activate
def test_the_days_311_is_asked_about_are_new_yorks_today_and_the_next_three():
    # Ten in the evening of the 21st in New York, and already the 22nd in UTC.
    late = datetime(2026, 12, 22, 3, 0, tzinfo=UTC)
    days = [date(2026, 12, 22), date(2026, 12, 24), CHRISTMAS_DAY]
    responses.post(BINABLE_URL, json={**CHRISTMAS_ANSWER, "collections": {"paper": {"dates": [str(d) for d in days]}}})
    for day in days[:2]:
        responses.get(calendar_url(day), json=calendar(day, ""))
    responses.get(calendar_url(CHRISTMAS_DAY), json=CHRISTMAS_DAY_CALENDAR)
    stored = fetch(provider(now=late), [NEW_YORK])[NEW_YORK]
    assert asked_of_311() == [calendar_url(day) for day in days[:2]]
    assert stored.collections == [BinCollection(fraction="paper", dates=days)]


def christmas_days_with_311_answering(answer: dict) -> None:
    """Check that six New York addresses keep every day, each day asked about once, when 311 answers `answer`."""
    responses.post(BINABLE_URL, json=CHRISTMAS_ANSWER)
    responses.get(calendar_url(CHRISTMAS_DAY), **answer)
    responses.get(calendar_url(BOXING_DAY), **answer)
    results = fetch(provider(now=CHRISTMAS_EVE), [NEW_YORK, *MORE_OF_NEW_YORK])
    assert len(results) == 6
    assert all(stored.collections == CHRISTMAS_DAYS for stored in results.values())
    assert asked_of_311() == [calendar_url(CHRISTMAS_DAY), calendar_url(BOXING_DAY)]


@pytest.mark.parametrize(
    ("answer", "logged"),
    [
        ({"body": requests.ConnectionError("portal.311.nyc.gov is unreachable")}, "ConnectionError"),
        ({"body": requests.Timeout()}, "Timeout"),
        ({"status": 500, "json": CHRISTMAS_DAY_CALENDAR}, "HTTPError 500"),
        ({"status": 404, "body": "<html>Not here</html>"}, "HTTPError 404"),
    ],
    ids=["unreachable", "timeout", "500", "404"],
)
@responses.activate
def test_when_311_cant_be_asked_every_day_is_kept_and_only_the_reason_logged(answer, logged, caplog):
    with caplog.at_level(logging.DEBUG):
        christmas_days_with_311_answering(answer)
    assert caplog.text.count(f"Couldn't ask NYC 311 whether collections are suspended: {logged}\n") == 2
    for text in ("5 AVE", "10118", "portal.311", "unreachable"):
        assert text not in caplog.text


@pytest.mark.parametrize(
    "answer",
    [
        {"body": "<html>The 311 portal</html>"},
        {"json": ["SUSPENDED"]},
        {"json": {"date": "12/25/2026", "results": "SUSPENDED"}},
        {"json": {"results": CHRISTMAS_DAY_CALENDAR["results"]}},
        {"json": {**CHRISTMAS_DAY_CALENDAR, "date": "12/25/2025"}},
    ],
    ids=["html", "a-list", "no-entries", "no-date", "another-day"],
)
@responses.activate
def test_an_answer_that_isnt_311s_calendar_for_the_day_keeps_every_day(answer, caplog):
    with caplog.at_level(logging.WARNING):
        christmas_days_with_311_answering(answer)
    assert caplog.text.count("Couldn't ask NYC 311 whether collections are suspended") == 2


@responses.activate
def test_no_other_address_has_311_asked():
    responses.post(BINABLE_URL, json=ANSWER)
    responses.post(BINABLE_URL, json=LONDON_ANSWER)
    # A US address someone else collects from, with New York's days.
    responses.post(BINABLE_URL, json={**CHRISTMAS_ANSWER, "provider": {"name": "LA Sanitation"}})
    results = fetch(provider(now=CHRISTMAS_EVE), [OSLO, LONDON, LOS_ANGELES])
    assert results[LOS_ANGELES].collections == CHRISTMAS_DAYS
    assert [call.request.url for call in responses.calls] == [BINABLE_URL] * 3


@responses.activate
def test_a_cycle_asks_311_about_each_day_once_for_all_its_new_york_addresses():
    clock = [CHRISTMAS_EVE]
    bins = BinsProvider(requests.Session(), "test-key", now=lambda: clock[0])
    members = [NEW_YORK, *MORE_OF_NEW_YORK]
    responses.post(BINABLE_URL, json=CHRISTMAS_ANSWER)
    responses.get(calendar_url(CHRISTMAS_DAY), json=CHRISTMAS_DAY_CALENDAR)
    responses.get(calendar_url(BOXING_DAY), json=calendar(BOXING_DAY, "DELAYED"))
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    asyncio.run(redis.sadd(keys.subscription(keys.ADDRESS), *members))
    runner = ProviderRunner(bins, redis)

    # Two batches.
    assert len(members) > bins.batch_size
    asyncio.run(runner.run_cycle())
    assert asked_of_311() == [calendar_url(CHRISTMAS_DAY), calendar_url(BOXING_DAY)]
    for member in members:
        stored = StoredBinCollections.model_validate_json(asyncio.run(redis.get(keys.bins(member))))
        assert [c.fraction for c in stored.collections] == ["paper", "residualWaste"]
        assert stored.collections[1].dates[0] == BOXING_DAY

    # A cycle the broker's change starts soon after asks Binable again, but not 311.
    clock[0] = CHRISTMAS_EVE + KEPT - timedelta(minutes=1)
    asyncio.run(runner.run_cycle())
    assert len(asked_of_311()) == 2

    # The next cycle asks again.
    clock[0] = CHRISTMAS_EVE + timedelta(seconds=bins.interval_s)
    asyncio.run(runner.run_cycle())
    assert asked_of_311()[2:] == [calendar_url(CHRISTMAS_DAY), calendar_url(BOXING_DAY)]


@responses.activate
def test_the_runner_writes_each_address_under_its_hash():
    responses.post(BINABLE_URL, json=ANSWER)
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    asyncio.run(redis.sadd(keys.subscription(keys.ADDRESS), OSLO))
    runner = ProviderRunner(provider(), redis)
    asyncio.run(runner.run_cycle())
    value = asyncio.run(redis.get(keys.bins(OSLO)))
    assert StoredBinCollections.model_validate_json(value).found
    assert 0 < asyncio.run(redis.ttl(keys.bins(OSLO))) <= keys.BINS_TTL_S
