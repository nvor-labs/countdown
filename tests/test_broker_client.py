"""The broker's internal API client (countdown_providers.broker) against mocked answers (responses).

What it sends (the token, the timeouts), which failures a GET tries again and a POST or DELETE never does, how a failed
answer becomes InternalApiError, and that nothing it raises or logs has the URL (a path can name a device), the token
or what the broker answered.
"""

import asyncio
import logging
import traceback

import fakeredis
import pytest
import requests
import responses

from countdown_providers import broker
from countdown_providers.broker import DEFAULT_URL, InternalApiError, InternalClient
from countdown_providers.config import Settings
from countdown_providers.runner import ProviderRunner
from countdown_shared.core import log_format
from countdown_shared.store import keys

BASE = "http://broker.test:5001"
TOKEN = "s3cret-internal-token"
# A path with a device's id in it, odd enough that finding it in a log can't be chance.
DEVICE = "dev-7f3a9c41e2"
PATH = f"/internal/providers/music/devices/{DEVICE}/token"
URL = BASE + PATH
# Something the broker answered, which mustn't be logged either.
BODY_SECRET = "access-token-from-the-broker"


class Sleeps(list[float]):
    """Records each backoff instead of sleeping it."""

    def __call__(self, seconds: float) -> None:
        self.append(seconds)


@pytest.fixture
def sleeps() -> Sleeps:
    return Sleeps()


@pytest.fixture
def client(sleeps) -> InternalClient:
    return InternalClient(BASE, TOKEN, session=requests.Session(), sleep=sleeps)


# --- What it sends ---------------------------------------------------------------


@responses.activate
def test_a_get_sends_the_token_and_returns_the_json_object(client):
    responses.get(URL, json={"access_token": "abc"})
    assert client.get_json(PATH) == {"access_token": "abc"}
    assert responses.calls[0].request.headers["Authorization"] == f"Bearer {TOKEN}"


class RecordingSession:
    """Stands in for a requests.Session: records what it was asked to send and answers 200 {}."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    def request(self, method, url, **kwargs):
        self.sent.append({"method": method, "url": url, **kwargs})
        response = requests.Response()
        response.status_code = 200
        response._content = b"{}"
        return response


@pytest.mark.parametrize("call", ["get_json", "post_json", "delete"])
def test_every_call_has_explicit_timeouts_and_never_follows_a_redirect(call):
    session = RecordingSession()
    client = InternalClient(BASE + "/", TOKEN, session=session)
    args = (PATH, {"a": 1}) if call == "post_json" else (PATH,)
    getattr(client, call)(*args)
    [sent] = session.sent
    assert sent["url"] == URL  # the base URL's trailing slash is dropped
    assert sent["timeout"] == (3, 10)
    assert sent["allow_redirects"] is False


@responses.activate
def test_a_post_sends_its_body_as_json(client):
    responses.post(URL, json={"ok": True}, match=[responses.matchers.json_params_matcher({"refresh": "x"})])
    assert client.post_json(PATH, {"refresh": "x"}) == {"ok": True}


@responses.activate
def test_a_delete_returns_nothing(client):
    responses.delete(URL, status=204)
    assert client.delete(PATH) is None


def test_a_relative_path_is_refused(client):
    with pytest.raises(ValueError, match="absolute"):
        client.get_json("internal/providers/glow/accounts")


# --- Trying again ----------------------------------------------------------------


@pytest.mark.parametrize("status", [502, 503, 504])
@responses.activate
def test_a_get_is_tried_again_on_a_gateway_error(client, sleeps, status):
    responses.get(URL, status=status)
    responses.get(URL, status=status)
    responses.get(URL, json={"ok": True})
    assert client.get_json(PATH) == {"ok": True}
    assert len(responses.calls) == 3
    assert sleeps == [0.5, 1.0]


@responses.activate
def test_a_get_gives_up_after_three_tries(client, sleeps):
    responses.get(URL, status=503, json={"error": "the internal API is off"})
    with pytest.raises(InternalApiError) as raised:
        client.get_json(PATH)
    assert len(responses.calls) == 3
    assert raised.value.status == 503
    assert raised.value.error == "the internal API is off"


@responses.activate
def test_a_get_is_tried_again_when_the_broker_cant_be_reached(client, sleeps):
    responses.get(URL, body=requests.ConnectionError("refused"))
    responses.get(URL, json={"ok": True})
    assert client.get_json(PATH) == {"ok": True}
    assert sleeps == [0.5]


@responses.activate
def test_an_unreachable_broker_is_an_internal_api_error_without_a_status(client):
    responses.get(URL, body=requests.ConnectionError(f"couldn't connect to {URL}"))
    with pytest.raises(InternalApiError) as raised:
        client.get_json(PATH)
    assert len(responses.calls) == 3
    assert raised.value.status is None
    assert raised.value.error is None


@pytest.mark.parametrize("status", [400, 401, 404, 500])
@responses.activate
def test_a_get_isnt_tried_again_on_any_other_failure(client, sleeps, status):
    responses.get(URL, status=status)
    with pytest.raises(InternalApiError):
        client.get_json(PATH)
    assert len(responses.calls) == 1
    assert sleeps == []


@pytest.mark.parametrize("method", ["post_json", "delete"])
@pytest.mark.parametrize("failure", [{"status": 503}, {"body": requests.ConnectionError("refused")}])
@responses.activate
def test_a_post_or_delete_is_tried_once(client, sleeps, method, failure):
    responses.add(responses.POST if method == "post_json" else responses.DELETE, URL, **failure)
    args = (PATH, {}) if method == "post_json" else (PATH,)
    with pytest.raises(InternalApiError):
        getattr(client, method)(*args)
    assert len(responses.calls) == 1
    assert sleeps == []


@responses.activate
def test_a_read_timeout_is_an_internal_api_error_and_isnt_tried_again(client):
    responses.get(URL, body=requests.ReadTimeout(f"read timed out: {URL}"))
    with pytest.raises(InternalApiError) as raised:
        client.get_json(PATH)
    assert len(responses.calls) == 1
    assert raised.value.status is None


# --- Failed answers ----------------------------------------------------------------


@responses.activate
def test_a_failed_answer_carries_its_status_and_the_brokers_error_code(client):
    responses.get(URL, status=404, json={"error": "not_linked"})
    with pytest.raises(InternalApiError) as raised:
        client.get_json(PATH)
    assert (raised.value.status, raised.value.error) == (404, "not_linked")


@pytest.mark.parametrize("body", [{"body": "<html>Bad Gateway</html>"}, {"json": {"error": 42}}, {"json": ["x"]}])
@responses.activate
def test_a_failed_answer_without_an_error_code_has_none(client, body):
    responses.delete(URL, status=409, **body)
    with pytest.raises(InternalApiError) as raised:
        client.delete(PATH)
    assert (raised.value.status, raised.value.error) == (409, None)


@pytest.mark.parametrize("body", [{"json": ["a", "list"]}, {"body": "not json"}])
@responses.activate
def test_a_2xx_that_isnt_a_json_object_is_an_internal_api_error(client, body):
    responses.get(URL, **body)
    with pytest.raises(InternalApiError) as raised:
        client.get_json(PATH)
    assert raised.value.status == 200


def test_the_error_can_be_raised_with_a_message_alone():
    # As the ported providers do, for an answer they can't use.
    error = InternalApiError("Internal API: the accounts weren't a list")
    assert (error.status, error.error) == (None, None)


# --- No token ----------------------------------------------------------------------


@pytest.mark.parametrize("call", ["get_json", "post_json", "delete"])
@responses.activate
def test_without_a_token_nothing_is_sent(call):
    client = InternalClient(BASE, "", session=requests.Session())
    assert not client.has_token
    args = (PATH, {}) if call == "post_json" else (PATH,)
    with pytest.raises(InternalApiError, match="INTERNAL_API_TOKEN"):
        getattr(client, call)(*args)
    assert len(responses.calls) == 0


# --- Settings ----------------------------------------------------------------------


def test_the_broker_is_on_the_hosts_loopback_by_default():
    settings = Settings.from_env({"BROKER_INTERNAL_URL": "", "INTERNAL_API_TOKEN": ""})
    assert settings.broker_internal_url == DEFAULT_URL == "http://127.0.0.1:5001"
    assert settings.internal_api_token is None
    assert not settings.broker().has_token


def test_the_brokers_url_and_token_come_from_the_environment():
    settings = Settings.from_env({"BROKER_INTERNAL_URL": BASE, "INTERNAL_API_TOKEN": TOKEN})
    client = settings.broker()
    assert client.base_url == BASE
    assert client.has_token
    assert TOKEN not in repr(settings)


# --- Logs --------------------------------------------------------------------------


@pytest.fixture
def production_logging(monkeypatch, caplog):
    """Set up the logging as every process's main() does (bar the JSON handler), at LOG_LEVEL=debug; undo it after."""
    monkeypatch.setenv("LOG_LEVEL", "debug")
    monkeypatch.setattr(log_format.logging, "basicConfig", lambda **kwargs: None)
    loggers = [logging.getLogger(name) for name in (*log_format.NOISY, *log_format.SILENCED)]
    levels = [logger.level for logger in loggers]
    log_format.configure_logging()
    caplog.set_level(logging.DEBUG)
    yield
    for logger, level in zip(loggers, levels, strict=True):
        logger.setLevel(level)


def assert_nothing_secret(text: str) -> None:
    for secret in (TOKEN, DEVICE, BODY_SECRET, BASE):
        assert secret not in text, f"{secret!r} is in:\n{text}"


class FailingProvider:
    """A provider whose fetch calls the broker, as a ported one does from its worker thread."""

    name = "fake"
    ttl_s = 60
    interval_s = 3600

    def __init__(self, client: InternalClient) -> None:
        self.client = client

    def output_key(self, item_id):
        return f"v1:fake:{item_id}"

    async def fetch(self, ids):
        return await asyncio.to_thread(self.client.get_json, PATH)


@responses.activate
def test_a_failing_call_logs_nothing_secret_even_with_its_traceback(production_logging, caplog, client):
    responses.get(URL, status=503, json={"error": "upstream_down", "detail": BODY_SECRET})
    responses.post(URL, body=requests.ConnectionError(f"couldn't connect to {URL}?token={TOKEN}"))
    responses.delete(URL, body=requests.ReadTimeout(f"read timed out: {URL}"))
    errors = []
    for call in (lambda: client.get_json(PATH), lambda: client.post_json(PATH, {}), lambda: client.delete(PATH)):
        with pytest.raises(InternalApiError) as raised:
            call()
        errors.append(raised.value)
        # A provider that logs the error itself, traceback and all.
        broker.logger.error("the call failed: %s", raised.value, exc_info=raised.value)

    assert caplog.records  # the retries' warnings and the errors above
    assert_nothing_secret(caplog.text)
    assert caplog.text.count("Traceback") == 3
    for error in errors:
        # The requests error it stands for, whose text has the URL, isn't chained to it.
        assert_nothing_secret("".join(traceback.format_exception(error)))


@responses.activate
def test_a_failing_call_in_a_provider_is_logged_by_the_runner_without_secrets(production_logging, caplog, client):
    responses.get(URL, status=500, json={"detail": BODY_SECRET})
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    asyncio.run(redis.sadd(keys.subscription("fake"), "one"))
    runner = ProviderRunner(FailingProvider(client), redis)

    assert asyncio.run(runner.run_cycle()) == 0

    assert "couldn't fetch" in caplog.text
    assert_nothing_secret(caplog.text)
