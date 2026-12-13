"""Where a postcode is, in the store: the value of `v1:location:<place>` (keys.location).

Written by provider-locations for each postcode in `v1:sub:postcode`, from postcodes.io (a UK postcode) or Kartverket's
address search (a Norwegian one, four digits), and read by the notice board for which sources it has about its place
and what they need from it (the bank holidays' division, the Met Office region, MetAlerts' place). Their answers are
kept in the fields the board uses (countdown_shared.tfl.models.Postcode, which both lookups give), so one shape serves
both countries:

    {"fetched_at": "2026-10-18T12:00:00Z", "postcode": "SE17 3LL", "found": true,
     "location": {"postcode": "SE17 3LL", "latitude": 51.48873, "longitude": -0.09766, "country": "England",
                  "region": "London", "admin_district": "Southwark"}}

A postcode that neither knows is written too, as `{"found": false, "location": null}`, so a board can say "Unknown
postcode" rather than wait for a location that will never come. tests/fixtures/locations.json has examples.

The value is the store contract's StoredLocation (countdown-api's store.yaml: `location`), with its Postcode, as
countdown-server reads it too (for MetAlerts' place in a touchscreen's notices). The contract's location.json
(countdown_api.fixtures) is an example. StoredLocation here is the contract's, checking too what its schema only
describes: a found postcode has a location, and one that wasn't found has none.
"""

from typing import Self

from pydantic import model_validator

from countdown_api import models


class StoredLocation(models.StoredLocation):
    """Where a postcode is, as looked up at `fetched_at`; or that it isn't one postcodes.io or Kartverket know."""

    @model_validator(mode="after")
    def _found_has_a_location(self) -> Self:
        if self.found != (self.location is not None):
            msg = "a found postcode has a location, and one that wasn't found has none"
            raise ValueError(msg)
        return self
