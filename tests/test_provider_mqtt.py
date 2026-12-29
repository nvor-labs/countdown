"""The providers' connection to Mosquitto (countdown_providers.mqtt), against a stand-in that speaks MQTT 5.

The client library is the real one. A real Mosquitto, with its rules for who may write what, is countdown-server's to
test.
"""

import asyncio
import contextlib
import json
import socket
import threading
import time
from datetime import UTC, datetime
from itertools import pairwise

import fakeredis
import pytest

from countdown_api.models import ApiCalls, ProviderState
from countdown_providers import mqtt
from countdown_providers import runner as runner_module
from countdown_providers.api_calls import CallCounter
from countdown_providers.config import Settings
from countdown_providers.mqtt import StatePublisher
from countdown_providers.runner import ProviderRunner, serve_all

RAN_AT = datetime(2026, 12, 22, 9, 15, tzinfo=UTC)
WEEK_S = 7 * 24 * 60 * 60
# Reason codes of MQTT 5's CONNACK.
ACCEPTED, NOT_AUTHORIZED = 0, 0x87
CONNECT, PUBLISH, PINGREQ = 1, 3, 12


def state(provider="tfl", took_s=1.0):
    calls = ApiCalls(since=RAN_AT, worked=1, throttled=0, refused=0, server_error=0, no_answer=0)
    return ProviderState(
        provider=provider,
        source="tfl",
        subscriptions=1,
        ran_at=RAN_AT,
        took_s=took_s,
        interval_s=30,
        api="ok",
        waiting_until=None,
        calls=calls,
    )


def until(condition, timeout_s=10):
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


class FakeMosquitto:
    """Takes MQTT 5 connections on `port`, answers each CONNECT with `reason`, and keeps what's published."""

    def __init__(self, port, reason=ACCEPTED):
        self.reason = reason
        self.connects = []
        self.published = []
        self._sockets = []
        self._listener = socket.create_server(("127.0.0.1", port))
        threading.Thread(target=self._accept, daemon=True).start()

    def last(self, provider="tfl"):
        """Return the last state kept for `provider`, as JSON; None if there's none."""
        return next(
            (m["state"] for m in reversed(self.published) if m["topic"] == f"v1/providers/{provider}/state"), None
        )

    def close(self):
        # shutdown() too: close() alone doesn't wake a thread that waits in accept() or recv().
        for sock in (self._listener, *self._sockets):
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()

    def _accept(self):
        while True:
            try:
                sock, _ = self._listener.accept()
            except OSError:
                return
            self._sockets.append(sock)
            threading.Thread(target=self._serve, args=(sock,), daemon=True).start()

    def _serve(self, sock):
        try:
            with sock, sock.makefile("rb") as stream:
                while head := stream.read(1):
                    self._answer(sock, head[0], stream.read(_varint(stream)))
                    if self.reason != ACCEPTED:
                        return
        except OSError:
            pass

    def _answer(self, sock, head, body):
        if head >> 4 == CONNECT:
            self.connects.append(body)
            sock.sendall(bytes([0x20, 3, 0, self.reason, 0]))
        elif head >> 4 == PINGREQ:
            sock.sendall(b"\xd0\x00")
        elif head >> 4 == PUBLISH:
            end = 2 + int.from_bytes(body[:2])
            packet_id, properties = body[end : end + 2], body[end + 3 : end + 3 + body[end + 2]]
            payload = body[end + 3 + len(properties) :]
            self.published.append(
                {
                    "topic": body[2:end].decode(),
                    "qos": head >> 1 & 3,
                    "retained": bool(head & 1),
                    "properties": properties,
                    "state": json.loads(payload),
                }
            )
            sock.sendall(b"\x40\x02" + packet_id)


def _varint(stream):
    value = shift = 0
    while True:
        byte = stream.read(1)[0]
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value
        shift += 7


@pytest.fixture
def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def mosquitto(port):
    """Start a stand-in on `port` when called; stop them all after the test."""
    started = []

    def _start(**kwargs):
        started.append(FakeMosquitto(port, **kwargs))
        return started[-1]

    yield _start
    for broker in started:
        broker.close()


@pytest.fixture
def publisher(monkeypatch, port):
    """Make a publisher to `port`, which tries again at once; close it after the test."""
    monkeypatch.setattr(mqtt, "RECONNECT_MIN_S", 0.01)
    monkeypatch.setattr(mqtt, "RECONNECT_MAX_S", 0.05)
    made = []

    def _make(password="pw"):
        made.append(StatePublisher("127.0.0.1", password, port=port))
        return made[-1]

    yield _make
    for each in made:
        each._client.disconnect()
        each._client.loop_stop()


# --- With Mosquitto there --------------------------------------------------------


def test_a_state_is_kept_on_its_providers_topic_for_a_week(mosquitto, publisher):
    broker = mosquitto()

    publisher().publish(state())

    until(lambda: broker.published)
    [message] = broker.published
    assert message == {
        "topic": "v1/providers/tfl/state",
        "qos": 1,
        "retained": True,
        "properties": bytes([2]) + WEEK_S.to_bytes(4),  # its Message Expiry Interval
        "state": json.loads(state().model_dump_json()),
    }
    assert b"\x00\x09providers\x00\x02pw" in broker.connects[0]  # who it signs in as


def test_every_provider_of_a_process_uses_one_connection(mosquitto, publisher):
    broker = mosquitto()
    one = publisher()

    one.publish(state("mta"))
    one.publish(state("mta-alerts"))

    until(lambda: broker.last("mta") and broker.last("mta-alerts"))
    assert len(broker.connects) == 1


# --- With it away ----------------------------------------------------------------


def test_publishing_never_waits_and_the_newest_state_is_sent_once_its_back(mosquitto, publisher, caplog):
    one = publisher()
    started = time.monotonic()
    for took_s in range(500):
        one.publish(state(took_s=took_s))
        one.publish(state("tfl-timetable", took_s=took_s))
    assert time.monotonic() - started < 1
    until(lambda: "No connection to Mosquitto" in caplog.text)

    broker = mosquitto()

    until(lambda: broker.last() and broker.last()["took_s"] == 499)
    until(lambda: (broker.last("tfl-timetable") or {}).get("took_s") == 499)
    # The one it had begun to send, and the newest of each: nothing piles up while it's away.
    assert len(broker.published) <= 3
    assert caplog.text.count("No connection to Mosquitto") == 1


def test_the_newest_state_is_the_last_sent_after_mosquitto_goes_and_comes_back(mosquitto, publisher):
    one = publisher()
    before = mosquitto()
    one.publish(state(took_s=1))
    until(before.last)
    before.close()

    for took_s in (2, 3, 4):
        one.publish(state(took_s=took_s))
    after = mosquitto()

    until(lambda: after.last() and after.last()["took_s"] == 4)
    sent = [message["state"]["took_s"] for message in after.published]
    assert all(earlier <= later for earlier, later in pairwise(sent))


def test_a_refused_sign_in_is_said_once_without_the_password(mosquitto, publisher, caplog):
    broker = mosquitto(reason=NOT_AUTHORIZED)

    publisher("hunter2").publish(state())

    until(lambda: len(broker.connects) >= 3)
    assert broker.published == []
    assert caplog.text.count("No connection to Mosquitto") == 1
    assert "hunter2" not in caplog.text


class FakeProvider:
    """A provider with nothing to fetch, every 10 ms."""

    id = "fake"
    name = "fake"
    ttl_s = 1
    interval_s = 0.01
    fixed_ids = ("a",)

    def __init__(self):
        self.calls = CallCounter()
        self.runs = 0
        self.enough = asyncio.Event()

    def output_key(self, item_id):
        return item_id

    async def fetch(self, ids):
        self.runs += 1
        if self.runs == 20:
            self.enough.set()
        return {}


@pytest.mark.parametrize("reason", [None, NOT_AUTHORIZED])
def test_no_run_waits_for_a_mosquitto_thats_away_or_refuses_the_sign_in(mosquitto, publisher, reason):
    if reason is not None:
        mosquitto(reason=reason)
    provider = FakeProvider()

    async def twenty_runs():
        runner = ProviderRunner(provider, fakeredis.FakeAsyncRedis(decode_responses=True), publisher=publisher())
        running = asyncio.create_task(runner.run())
        await asyncio.wait_for(provider.enough.wait(), timeout=5)
        runner.stop()
        await asyncio.wait_for(running, timeout=5)

    asyncio.run(twenty_runs())


# --- What the environment says ---------------------------------------------------


def test_with_a_host_and_a_password_there_is_a_publisher(monkeypatch):
    made = []
    monkeypatch.setattr("countdown_providers.config.StatePublisher", lambda *args: made.append(args) or "publisher")

    settings = Settings.from_env({"MQTT_HOST": "mosquitto", "MQTT_PASSWORD": "hunter2"})

    assert settings.state_publisher() == "publisher"
    assert made == [("mosquitto", "hunter2")]
    assert "hunter2" not in repr(settings)


@pytest.mark.parametrize("env", [{}, {"MQTT_HOST": ""}, {"MQTT_PASSWORD": "pw"}])
def test_without_a_host_nothing_is_published_or_said(env, caplog):
    assert Settings.from_env(env).state_publisher() is None
    assert caplog.text == ""


@pytest.mark.parametrize("env", [{}, {"MQTT_PASSWORD": ""}])
def test_without_a_password_nothing_is_published_and_the_log_says_so(env, caplog):
    assert Settings.from_env({"MQTT_HOST": "mosquitto"} | env).state_publisher() is None
    assert "No MQTT_PASSWORD" in caplog.text


def test_a_processs_providers_share_its_publisher(monkeypatch):
    publishers = []

    class Runner:
        def __init__(self, provider, redis, *, shard, publisher):
            publishers.append(publisher)

        async def run(self):
            pass

    monkeypatch.setattr(runner_module, "ProviderRunner", Runner)
    monkeypatch.setattr(Settings, "state_publisher", lambda self: object())

    asyncio.run(serve_all([FakeProvider(), FakeProvider()], Settings()))

    assert publishers[0] is publishers[1]
