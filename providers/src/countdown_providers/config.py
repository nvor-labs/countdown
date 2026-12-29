"""The settings every provider reads from its environment. A provider's own (TFL_APP_KEY...) are read by its main()."""

import logging
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from redis import Redis as SyncRedis
from redis.asyncio import Redis

from countdown_providers.broker import DEFAULT_URL as DEFAULT_BROKER_INTERNAL_URL
from countdown_providers.broker import InternalClient
from countdown_providers.mqtt import StatePublisher
from countdown_providers.oauth import DEFAULT_SA_TOKEN_PATH as DEFAULT_OAUTH_SA_TOKEN_PATH
from countdown_providers.oauth import FederatedTokenProvider
from countdown_providers.sharding import Shard

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = logging.getLogger(__name__)

# A Redis on this machine, for development: the cluster sets REDIS_URL.
DEFAULT_REDIS_URL = "redis://127.0.0.1:6379/0"
# Seconds for the runner's client (Settings.redis) to connect, and between checks that an idle connection still works.
# It has no read timeout: its subscription waits on the socket for as long as no message comes.
REDIS_CONNECT_TIMEOUT_S = 5
REDIS_HEALTH_CHECK_S = 30
# Seconds for a synchronous client (Settings.sync_redis) to connect, and to wait for an answer.
SYNC_REDIS_TIMEOUT_S = 5


@dataclass(frozen=True)
class Settings:
    """REDIS_*, SHARD_*, BROKER_INTERNAL_URL, INTERNAL_API_TOKEN, OAUTH_* and MQTT_*."""

    redis_url: str = DEFAULT_REDIS_URL
    # Separate from the URL so the secret needn't be spliced into one. None: the URL's own, or none.
    redis_password: str | None = field(default=None, repr=False)
    shard: Shard = field(default_factory=Shard)
    # The broker's internal API (broker.InternalClient), for the providers that ask it for what only it has. Only
    # those get the token, so it is optional here: without it their calls fail, and nothing else minds.
    broker_internal_url: str = DEFAULT_BROKER_INTERNAL_URL
    internal_api_token: str | None = field(default=None, repr=False)
    # For calling it with an OAuth access token from Pocket ID instead (oauth.FederatedTokenProvider): Pocket ID's
    # token endpoint, the pod's client there, the audience to ask for (the broker's internal API; without one the
    # token is made out to the client itself) and where the pod's ServiceAccount token for Pocket ID is mounted.
    # None of them is a secret. Only the providers that ask the broker get them, and only with the first two set is an
    # OAuth token used.
    oauth_token_url: str | None = None
    oauth_client_id: str | None = None
    oauth_audience: str | None = None
    oauth_sa_token_path: str = DEFAULT_OAUTH_SA_TOKEN_PATH
    # The Mosquitto to tell how the providers are (state_publisher). Without a host they tell nobody.
    mqtt_host: str | None = None
    mqtt_password: str | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Settings:
        """Read the settings from `env`; an unset or empty variable takes its default. Raises on a bad shard."""
        return cls(
            redis_url=env.get("REDIS_URL") or DEFAULT_REDIS_URL,
            redis_password=env.get("REDIS_PASSWORD") or None,
            shard=Shard(int(env.get("SHARD_INDEX") or 0), int(env.get("SHARD_COUNT") or 1)),
            broker_internal_url=env.get("BROKER_INTERNAL_URL") or DEFAULT_BROKER_INTERNAL_URL,
            internal_api_token=env.get("INTERNAL_API_TOKEN") or None,
            oauth_token_url=env.get("OAUTH_TOKEN_URL") or None,
            oauth_client_id=env.get("OAUTH_CLIENT_ID") or None,
            oauth_audience=env.get("OAUTH_AUDIENCE") or None,
            oauth_sa_token_path=env.get("OAUTH_SA_TOKEN_PATH") or DEFAULT_OAUTH_SA_TOKEN_PATH,
            mqtt_host=env.get("MQTT_HOST") or None,
            mqtt_password=env.get("MQTT_PASSWORD") or None,
        )

    def redis(self, *, decode_responses: bool = True) -> Redis:
        """Make a Redis client. It connects on first use, so this never fails for an unreachable Redis.

        By default it decodes what it reads (ids and keys come back as str, not bytes), as the runner needs;
        `decode_responses=False` makes one that answers a value's own bytes, for a provider that stores a file's (the
        backgrounds' pictures). It waits REDIS_CONNECT_TIMEOUT_S to connect, keeps its sockets alive, and checks a
        connection idle for REDIS_HEALTH_CHECK_S before using it.
        """
        options: dict[str, Any] = {
            "decode_responses": decode_responses,
            "socket_connect_timeout": REDIS_CONNECT_TIMEOUT_S,
            "socket_keepalive": True,
            "health_check_interval": REDIS_HEALTH_CHECK_S,
        }
        # Only pass the password if there is one: password=None would override one in the URL.
        if self.redis_password:
            options["password"] = self.redis_password
        return Redis.from_url(self.redis_url, **options)

    def sync_redis(self) -> SyncRedis:
        """Make a synchronous client to the same Redis, which decodes, as the runner's does, and times out.

        For a provider whose cycle runs in a worker thread and reads and writes the store from there with redis-py's
        own calls (the developer, parcel and music providers): the runner's client is asynchronous. It connects on
        first use, so this never fails for an unreachable Redis; it waits SYNC_REDIS_TIMEOUT_S to connect and for each
        answer.
        """
        options: dict[str, Any] = {
            "decode_responses": True,
            "socket_timeout": SYNC_REDIS_TIMEOUT_S,
            "socket_connect_timeout": SYNC_REDIS_TIMEOUT_S,
        }
        # Only pass the password if there is one: password=None would override one in the URL.
        if self.redis_password:
            options["password"] = self.redis_password
        return SyncRedis.from_url(self.redis_url, **options)

    def broker(self) -> InternalClient:
        """Make a client for the broker's internal API. Nothing is read or sent until a call, so this never fails.

        With OAUTH_TOKEN_URL and OAUTH_CLIENT_ID its calls go with an OAuth token from Pocket ID, and with
        INTERNAL_API_TOKEN, if that is set too, only when Pocket ID gives none or the broker refuses it. Otherwise
        they go with INTERNAL_API_TOKEN, as before. With neither, every call raises InternalApiError before sending
        anything; a provider that needs the broker checks `has_token` in its main() to say so at start.
        """
        token_provider = None
        if self.oauth_token_url and self.oauth_client_id:
            token_provider = FederatedTokenProvider(
                self.oauth_token_url,
                self.oauth_client_id,
                self.oauth_audience,
                self.oauth_sa_token_path,
            )
        return InternalClient(self.broker_internal_url, self.internal_api_token, token_provider=token_provider)

    def state_publisher(self) -> StatePublisher | None:
        """Start the process's connection to Mosquitto, for how its providers are; None without a host or a password.

        It connects in the background, so this never waits or fails for an unreachable Mosquitto.
        """
        if self.mqtt_host is None:
            return None
        if self.mqtt_password is None:
            logger.warning("No MQTT_PASSWORD: Mosquitto isn't told how the providers are")
            return None
        return StatePublisher(self.mqtt_host, self.mqtt_password)
