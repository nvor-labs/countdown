"""The providers' connection to Mosquitto, which keeps each one's last state for Devi.

One connection for each process, made as it starts and made again by itself whenever it's lost. A run never waits for it
and never hears of it: `publish` only notes the state, and a thread of the publisher's own sends it. A state replaces
the one before it, so only each provider's newest is kept while it waits.

One is sent at a time, the next once Mosquitto has said it has the last (QoS 1). The client library (paho) would queue
them itself, but would then keep every state of an outage, and after a reconnect could send a new one ahead of an older
one it sends again.
"""

import logging
import threading
from typing import TYPE_CHECKING

from paho.mqtt.client import Client, MQTTv5
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

if TYPE_CHECKING:
    from paho.mqtt.reasoncodes import ReasonCode

    from countdown_api.models import ProviderState

logger = logging.getLogger(__name__)

PORT = 1883
# Every provider's user, which may write their states and nothing else (nvor-labs/cluster, countdown/mosquitto.yaml).
USERNAME = "providers"
# How long Mosquitto keeps a state: one of a provider that's gone doesn't stay for good.
KEPT_S = 7 * 24 * 60 * 60
# How long to wait before connecting again, doubled from the first to the second at each failure.
RECONNECT_MIN_S, RECONNECT_MAX_S = 1, 60


class StatePublisher:
    """Publishes the states of a process's providers to one Mosquitto, in the background."""

    def __init__(self, host: str, password: str, *, port: int = PORT) -> None:
        """Start connecting to the Mosquitto at `host`."""
        # By topic: the state still to send.
        self._waiting: dict[str, str] = {}
        # Held for _waiting, and told when something is put there.
        self._changed = threading.Condition()
        self._acknowledged = threading.Event()
        self._is_down = False
        # No client id: Mosquitto makes one up.
        self._client = Client(CallbackAPIVersion.VERSION2, protocol=MQTTv5)
        self._client.username_pw_set(USERNAME, password)
        self._client.reconnect_delay_set(RECONNECT_MIN_S, RECONNECT_MAX_S)
        self._client.on_connect = self._on_connect
        self._client.on_connect_fail = self._on_connect_fail
        self._client.on_disconnect = self._on_disconnect
        self._client.on_publish = self._on_publish
        self._client.connect_async(host, port)
        self._client.loop_start()
        threading.Thread(target=self._send_forever, name="state-publisher", daemon=True).start()

    def publish(self, state: ProviderState) -> None:
        """Make `state` what Mosquitto has for its provider, once it can be reached. Never waits and never raises.

        It takes the place of one still waiting.
        """
        with self._changed:
            # With its nulls: the contract requires every field.
            self._waiting[f"v1/providers/{state.provider}/state"] = state.model_dump_json()
            self._changed.notify()

    def _send_forever(self) -> None:
        properties = Properties(PacketTypes.PUBLISH)
        properties.MessageExpiryInterval = KEPT_S
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self._waiting)
                topic = next(iter(self._waiting))
                payload = self._waiting.pop(topic)
            self._acknowledged.clear()
            # Without a connection the client keeps it, and sends it, again if need be, once there is one.
            self._client.publish(topic, payload, qos=1, retain=True, properties=properties)
            self._acknowledged.wait()

    # The client's own thread calls these.

    def _on_publish(
        self, _client: Client, _userdata: object, _mid: int, reason: ReasonCode, _properties: object
    ) -> None:
        if reason.is_failure:
            logger.warning("Mosquitto refused a provider's state (%s)", reason)
        self._acknowledged.set()

    def _on_connect(
        self, _client: Client, _userdata: object, _flags: object, reason: ReasonCode, _properties: object
    ) -> None:
        if reason.is_failure:
            self._say_down(str(reason))
        elif self._is_down:
            self._is_down = False
            logger.info("Connected to Mosquitto again")

    def _on_connect_fail(self, _client: Client, _userdata: object) -> None:
        self._say_down("can't connect")

    def _on_disconnect(
        self, _client: Client, _userdata: object, _flags: object, reason: ReasonCode, _properties: object
    ) -> None:
        self._say_down(str(reason))

    def _say_down(self, why: str) -> None:
        # Once, not at each try.
        if not self._is_down:
            self._is_down = True
            logger.warning("No connection to Mosquitto (%s); how the providers are waits for it", why)
