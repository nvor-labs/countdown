"""Placing a UK postcode with postcodes.io (provider-locations is the one caller)."""

import re
from http import HTTPStatus
from typing import TYPE_CHECKING

from countdown_shared.core.http_session import DEFAULT_TIMEOUT
from countdown_shared.tfl.models import Postcode, PostcodeResponse

if TYPE_CHECKING:
    import requests

POSTCODES_URL = "https://api.postcodes.io/postcodes"

_OUTCODE = r"[A-Z]{1,2}\d[A-Z\d]?"
FULL_POSTCODE = re.compile(rf"{_OUTCODE}\s*\d[A-Z]{{2}}", re.IGNORECASE)


def lookup_postcode(session: requests.Session, postcode: str) -> Postcode | None:
    """Look up where a UK postcode is: coordinates, country, English region and local authority.

    None if postcodes.io doesn't know it (a typo, or a terminated postcode); raises if postcodes.io can't be reached,
    so the caller can try again later.
    """
    response = session.get(f"{POSTCODES_URL}/{postcode.strip()}", timeout=DEFAULT_TIMEOUT)
    if response.status_code == HTTPStatus.NOT_FOUND:
        return None
    response.raise_for_status()
    return PostcodeResponse.model_validate_json(response.content).result
