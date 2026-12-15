"""A synchronous client for the store, for a provider whose cycle runs in a worker thread with redis-py's own calls.

The developer and parcel providers, moved here from countdown-server, read and write the store as they poll each device
(GitHub's ETag cache, the last parcels, the render queue), from the thread their requests run in, as they did there. The
runner's client is asynchronous, so each has a client of its own, to the same Redis (config.Settings' REDIS_URL and
REDIS_PASSWORD), with the timeouts countdown-server's providers had. The parcel provider imports it from here.
"""

from typing import TYPE_CHECKING, Any

import redis

if TYPE_CHECKING:
    from countdown_providers.config import Settings

# Seconds to connect, and to wait for an answer.
SOCKET_TIMEOUT_S = 5


def connect(settings: Settings) -> redis.Redis:
    """Return a client that decodes (decode_responses=True), as the runner's does. It connects on first use."""
    options: dict[str, Any] = {
        "decode_responses": True,
        "socket_timeout": SOCKET_TIMEOUT_S,
        "socket_connect_timeout": SOCKET_TIMEOUT_S,
    }
    # Only pass the password if there is one: password=None would override one in the URL.
    if settings.redis_password:
        options["password"] = settings.redis_password
    return redis.Redis.from_url(settings.redis_url, **options)
