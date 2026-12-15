"""Where the providers fetch a US screen's data from: Zippopotam for its ZIP code's place, the NWS for its alerts.

provider-locations asks Zippopotam (lookup_us_zip); the NWS provider asks the National Weather Service (NWS_ALERTS_URL)
for the alerts in force at that place. Both are keyless.
"""

import re
from http import HTTPStatus
from typing import TYPE_CHECKING

from countdown_shared.core.http_session import DEFAULT_TIMEOUT
from countdown_shared.tfl.models import Postcode

if TYPE_CHECKING:
    import requests

# As the broker writes a US postcode: a five-digit ZIP code ("10001"), never ZIP+4.
US_ZIP = re.compile(r"[0-9]{5}")
ZIPPOPOTAM_URL = "https://api.zippopotam.us/us"
NWS_ALERTS_URL = "https://api.weather.gov/alerts/active"
# api.weather.gov refuses requests that don't say who's asking (https://www.weather.gov/documentation/services-web-api).
# A generic client name and where it's from, as for MET Norway: no one's email.
NWS_HEADERS = {
    "User-Agent": "countdown https://github.com/nvor-labs/countdown",
    "Accept": "application/geo+json",
}
# The country Postcode.country names for a US ZIP code.
UNITED_STATES = "United States"


def is_us_zip(postcode: str) -> bool:
    """Whether `postcode`, in the broker's canonical form, is a US ZIP code: five digits ("10001")."""
    return US_ZIP.fullmatch(postcode) is not None


def lookup_us_zip(session: requests.Session, zip_code: str) -> Postcode | None:
    """Look up where a US ZIP code is, as a Postcode: its first place's point, in the United States.

    With no district: the contract's is the county, which Zippopotam doesn't say (its place name is the town, "New York
    City"). provider-locations' lookup, which it stores for the board (keys.location). None if Zippopotam doesn't know
    it; raises if Zippopotam can't be reached, so the caller can try again later.
    """
    response = session.get(f"{ZIPPOPOTAM_URL}/{zip_code.strip()}", timeout=DEFAULT_TIMEOUT)
    if response.status_code == HTTPStatus.NOT_FOUND:
        return None
    response.raise_for_status()
    places = response.json().get("places") or []
    if not places:
        return None
    place = places[0]
    try:
        latitude, longitude = float(place["latitude"]), float(place["longitude"])
    except KeyError, TypeError, ValueError:
        return None
    return Postcode(
        postcode=zip_code.strip(),
        latitude=latitude,
        longitude=longitude,
        country=UNITED_STATES,
    )
