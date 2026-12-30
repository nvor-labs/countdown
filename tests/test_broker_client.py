"""The broker's internal API client (countdown_providers.broker) against mocked answers (responses).

What it sends (the token, the timeouts), which failures a GET tries again and a POST or DELETE never does, how a failed
answer becomes InternalApiError, and that nothing it raises or logs has the URL (a path can name a device), the token
or what the broker answered. With a token provider (countdown_providers.oauth, against a mocked Pocket ID): that a call
goes with its OAuth token, what a 401 does, and when the call goes with INTERNAL_API_TOKEN after all.
"""

import asyncio
import logging
import traceback
from urllib.parse import parse_qsl

import fakeredis
import pytest
import requests
import responses

from countdown_providers import broker
from countdown_providers.broker import DEFAULT_URL, InternalApiError, InternalClient
from countdown_providers.config import Settings
from countdown_providers.oauth import DEFAULT_SA_TOKEN_PATH, FederatedTokenProvider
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
# Pocket ID, the pod's client there and its ServiceAccount token, and the OAuth tokens Pocket ID gives for it.
TOKEN_URL = "https://id.countdown.test/api/oidc/token"
CLIENT_ID = "countdown-provider-music"
AUDIENCE = "https://internal.countdown.test"
SA_TOKEN = "sa-token-from-the-kubelet"
OAUTH_TOKEN = "oauth-token-from-pocket-id"
NEXT_OAUTH_TOKEN = "the-next-oauth-token-from-pocket-id"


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


# --- OAuth tokens ------------------------------------------------------------------


class Clock:
    """A monotonic clock that only a test moves."""

    def __init__(self) -> None:
        self.now = 5000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def sa_token_file(tmp_path):
    path = tmp_path / "pocket-id"
    path.write_text(SA_TOKEN)
    return path


@pytest.fixture
def token_provider(sa_token_file) -> FederatedTokenProvider:
    return FederatedTokenProvider(TOKEN_URL, CLIENT_ID, AUDIENCE, str(sa_token_file), session=requests.Session())


@pytest.fixture
def oauth_client(token_provider, sleeps, clock) -> InternalClient:
    """Return a client with both: a token provider, and INTERNAL_API_TOKEN to fall back to."""
    return InternalClient(
        BASE, TOKEN, session=requests.Session(), sleep=sleeps, token_provider=token_provider, monotonic=clock
    )


@pytest.fixture
def oauth_only_client(token_provider, sleeps, clock) -> InternalClient:
    """Return a client with a token provider alone, as once the broker takes nothing but OAuth tokens."""
    return InternalClient(
        BASE, None, session=requests.Session(), sleep=sleeps, token_provider=token_provider, monotonic=clock
    )


METHODS = {"get_json": responses.GET, "post_json": responses.POST, "delete": responses.DELETE}


def pocket_id_gives(*tokens: str) -> None:
    """Have Pocket ID answer each of `tokens` in turn, the last one from then on."""
    for token in tokens:
        responses.post(TOKEN_URL, json={"access_token": token, "token_type": "Bearer", "expires_in": 3600})


def broker_answers(call: str, *answers: dict) -> None:
    """Have the broker give each of `answers` in turn, the last one from then on."""
    for answer in answers:
        responses.add(METHODS[call], URL, **answer)


def make(client: InternalClient, call: str) -> object:
    args = (PATH, {"a": 1}) if call == "post_json" else (PATH,)
    return getattr(client, call)(*args)


def bearers() -> list[str]:
    """Return the token each request to the broker went with, in order."""
    return [
        str(call.request.headers["Authorization"]).removeprefix("Bearer ")
        for call in responses.calls
        if call.request.url == URL
    ]


def token_requests() -> int:
    return sum(call.request.url == TOKEN_URL for call in responses.calls)


# How the warning that a call went with INTERNAL_API_TOKEN starts; why follows.
FALLBACK = "Internal API: calling with INTERNAL_API_TOKEN"


def fallback_warnings(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == broker.logger.name and record.getMessage().startswith(FALLBACK)
    ]


OK = {"status": 200, "json": {"ok": True}}
UNAUTHORIZED = {"status": 401, "json": {"error": "unauthorized"}}


@pytest.mark.parametrize("call", METHODS)
@responses.activate
def test_with_a_token_provider_a_call_goes_with_its_oauth_token(oauth_client, caplog, call):
    pocket_id_gives(OAUTH_TOKEN)
    broker_answers(call, OK)
    make(oauth_client, call)
    assert bearers() == [OAUTH_TOKEN]
    assert not caplog.records


@responses.activate
def test_the_oauth_token_is_fetched_once_for_many_calls(oauth_client):
    pocket_id_gives(OAUTH_TOKEN)
    broker_answers("get_json", OK)
    for _ in range(3):
        assert oauth_client.get_json(PATH) == {"ok": True}
    assert bearers() == [OAUTH_TOKEN] * 3
    assert token_requests() == 1


@responses.activate
def test_a_token_provider_alone_is_enough_to_call_with(oauth_only_client):
    pocket_id_gives(OAUTH_TOKEN)
    broker_answers("get_json", OK)
    assert oauth_only_client.has_token
    assert oauth_only_client.get_json(PATH) == {"ok": True}
    assert bearers() == [OAUTH_TOKEN]


@pytest.mark.parametrize("call", METHODS)
@responses.activate
def test_a_401_gets_the_call_sent_once_more_with_a_new_oauth_token(oauth_client, sleeps, caplog, call):
    pocket_id_gives(OAUTH_TOKEN, NEXT_OAUTH_TOKEN)
    broker_answers(call, UNAUTHORIZED, OK)
    make(oauth_client, call)
    assert bearers() == [OAUTH_TOKEN, NEXT_OAUTH_TOKEN]
    assert token_requests() == 2
    assert sleeps == []
    assert not caplog.records  # nothing above debug: it worked


@responses.activate
def test_the_new_oauth_token_is_the_one_kept(oauth_client):
    pocket_id_gives(OAUTH_TOKEN, NEXT_OAUTH_TOKEN)
    broker_answers("get_json", UNAUTHORIZED, OK)
    oauth_client.get_json(PATH)
    oauth_client.get_json(PATH)
    assert bearers() == [OAUTH_TOKEN, NEXT_OAUTH_TOKEN, NEXT_OAUTH_TOKEN]
    assert token_requests() == 2


@pytest.mark.parametrize("call", METHODS)
@responses.activate
def test_a_second_401_sends_the_call_with_the_shared_token(oauth_client, caplog, call):
    pocket_id_gives(OAUTH_TOKEN, NEXT_OAUTH_TOKEN)
    broker_answers(call, UNAUTHORIZED, UNAUTHORIZED, OK)
    make(oauth_client, call)
    assert bearers() == [OAUTH_TOKEN, NEXT_OAUTH_TOKEN, TOKEN]
    assert fallback_warnings(caplog) == [f"{FALLBACK}, as the broker answered 401 to a new OAuth token"]


@responses.activate
def test_a_401_to_the_shared_token_too_is_the_answer(oauth_client):
    pocket_id_gives(OAUTH_TOKEN, NEXT_OAUTH_TOKEN)
    broker_answers("get_json", UNAUTHORIZED)
    with pytest.raises(InternalApiError) as raised:
        oauth_client.get_json(PATH)
    assert (raised.value.status, raised.value.error) == (401, "unauthorized")
    assert bearers() == [OAUTH_TOKEN, NEXT_OAUTH_TOKEN, TOKEN]


@pytest.mark.parametrize("call", METHODS)
@responses.activate
def test_without_a_shared_token_a_second_401_is_the_answer(oauth_only_client, caplog, call):
    pocket_id_gives(OAUTH_TOKEN, NEXT_OAUTH_TOKEN)
    broker_answers(call, UNAUTHORIZED)
    with pytest.raises(InternalApiError) as raised:
        make(oauth_only_client, call)
    assert (raised.value.status, raised.value.error) == (401, "unauthorized")
    assert bearers() == [OAUTH_TOKEN, NEXT_OAUTH_TOKEN]
    assert not fallback_warnings(caplog)


NO_TOKEN = [
    pytest.param({"status": 400, "json": {"error": "invalid_client"}}, "Pocket ID answered 400", id="refused"),
    pytest.param({"status": 503}, "Pocket ID answered 503", id="down"),
    pytest.param(
        {"body": requests.ConnectionError("refused")}, "the request failed (ConnectionError)", id="unreachable"
    ),
    pytest.param({"body": requests.ConnectTimeout("timed out")}, "the request failed (ConnectTimeout)", id="timeout"),
    pytest.param({"json": {"token_type": "Bearer"}}, "Pocket ID answered 200 without an access token", id="no token"),
]


@pytest.mark.parametrize("call", METHODS)
@pytest.mark.parametrize(("pocket_id", "why"), NO_TOKEN)
@responses.activate
def test_when_pocket_id_gives_no_token_the_call_goes_with_the_shared_token(oauth_client, caplog, call, pocket_id, why):
    responses.post(TOKEN_URL, **pocket_id)
    broker_answers(call, OK)
    make(oauth_client, call)
    assert bearers() == [TOKEN]
    assert fallback_warnings(caplog) == [f"{FALLBACK}, as Pocket ID gave no token (OAuth token: {why})"]


@responses.activate
def test_without_a_service_account_token_the_call_goes_with_the_shared_token(oauth_client, sa_token_file, caplog):
    # The settings are there, but the pod has no projected token yet.
    sa_token_file.unlink()
    broker_answers("get_json", OK)
    assert oauth_client.get_json(PATH) == {"ok": True}
    assert bearers() == [TOKEN]
    assert token_requests() == 0
    assert "couldn't read the ServiceAccount token (FileNotFoundError)" in fallback_warnings(caplog)[0]


@pytest.mark.parametrize("call", METHODS)
@responses.activate
def test_when_pocket_id_gives_no_token_and_there_is_no_shared_one_nothing_is_sent(oauth_only_client, caplog, call):
    responses.post(TOKEN_URL, status=400, json={"error": "invalid_client"})
    with pytest.raises(InternalApiError) as raised:
        make(oauth_only_client, call)
    assert raised.value.status is None
    assert "Pocket ID gave no token and INTERNAL_API_TOKEN isn't set" in str(raised.value)
    assert "(OAuth token: Pocket ID answered 400)" in str(raised.value)
    assert bearers() == []
    assert not fallback_warnings(caplog)


@responses.activate
def test_when_no_new_token_follows_a_401_the_call_goes_with_the_shared_token(oauth_client, caplog):
    pocket_id_gives(OAUTH_TOKEN)
    responses.post(TOKEN_URL, status=503)
    broker_answers("post_json", UNAUTHORIZED, OK)
    assert oauth_client.post_json(PATH, {}) == {"ok": True}
    assert bearers() == [OAUTH_TOKEN, TOKEN]
    assert "Pocket ID answered 503" in fallback_warnings(caplog)[0]


@responses.activate
def test_the_shared_token_is_for_that_call_alone(oauth_client):
    responses.post(TOKEN_URL, status=503)
    pocket_id_gives(OAUTH_TOKEN)
    broker_answers("get_json", OK)
    oauth_client.get_json(PATH)
    oauth_client.get_json(PATH)
    assert bearers() == [TOKEN, OAUTH_TOKEN]


@pytest.mark.parametrize("status", [400, 403, 404, 409, 500])
@pytest.mark.parametrize("call", METHODS)
@responses.activate
def test_only_a_401_gets_another_token(oauth_client, sleeps, caplog, call, status):
    # A 403 is the broker's answer to another provider's token: the shared token mustn't open the route instead.
    pocket_id_gives(OAUTH_TOKEN, NEXT_OAUTH_TOKEN)
    broker_answers(call, {"status": status}, OK)
    with pytest.raises(InternalApiError) as raised:
        make(oauth_client, call)
    assert raised.value.status == status
    assert bearers() == [OAUTH_TOKEN]
    assert sleeps == []
    assert not caplog.records


@pytest.mark.parametrize("call", ["post_json", "delete"])
@pytest.mark.parametrize("failure", [{"status": 503}, {"body": requests.ConnectionError("refused")}])
@responses.activate
def test_a_post_or_delete_with_an_oauth_token_is_still_tried_once(oauth_client, sleeps, call, failure):
    pocket_id_gives(OAUTH_TOKEN, NEXT_OAUTH_TOKEN)
    broker_answers(call, failure, OK)
    with pytest.raises(InternalApiError):
        make(oauth_client, call)
    assert bearers() == [OAUTH_TOKEN]
    assert sleeps == []


@pytest.mark.parametrize("call", ["post_json", "delete"])
@pytest.mark.parametrize("failure", [{"status": 503}, {"body": requests.ConnectionError("refused")}])
@responses.activate
def test_a_post_or_delete_sent_again_after_a_401_isnt_sent_a_third_time(oauth_client, sleeps, call, failure):
    pocket_id_gives(OAUTH_TOKEN, NEXT_OAUTH_TOKEN)
    broker_answers(call, UNAUTHORIZED, failure, OK)
    with pytest.raises(InternalApiError):
        make(oauth_client, call)
    assert bearers() == [OAUTH_TOKEN, NEXT_OAUTH_TOKEN]
    assert sleeps == []


@pytest.mark.parametrize("call", ["post_json", "delete"])
@responses.activate
def test_a_post_or_delete_sent_with_the_shared_token_isnt_sent_again_on_a_5xx(oauth_client, sleeps, call):
    pocket_id_gives(OAUTH_TOKEN, NEXT_OAUTH_TOKEN)
    broker_answers(call, UNAUTHORIZED, UNAUTHORIZED, {"status": 503}, OK)
    with pytest.raises(InternalApiError) as raised:
        make(oauth_client, call)
    assert raised.value.status == 503
    assert bearers() == [OAUTH_TOKEN, NEXT_OAUTH_TOKEN, TOKEN]
    assert sleeps == []


@responses.activate
def test_a_get_with_an_oauth_token_is_still_tried_again_on_a_gateway_error(oauth_client, sleeps):
    pocket_id_gives(OAUTH_TOKEN)
    broker_answers("get_json", {"status": 503}, {"body": requests.ConnectionError("refused")}, OK)
    assert oauth_client.get_json(PATH) == {"ok": True}
    assert bearers() == [OAUTH_TOKEN] * 3
    assert token_requests() == 1
    assert sleeps == [0.5, 1.0]


@responses.activate
def test_the_fallback_is_warned_of_again_only_after_five_minutes(oauth_client, clock, caplog):
    responses.post(TOKEN_URL, status=503)
    broker_answers("get_json", OK)
    for _ in range(3):
        oauth_client.get_json(PATH)
    clock.advance(299)
    oauth_client.get_json(PATH)
    assert bearers() == [TOKEN] * 4
    assert len(fallback_warnings(caplog)) == 1
    clock.advance(1)
    oauth_client.get_json(PATH)
    oauth_client.get_json(PATH)
    assert len(fallback_warnings(caplog)) == 2


@responses.activate
def test_another_reason_for_the_fallback_is_warned_of_at_once(oauth_client, caplog):
    responses.post(TOKEN_URL, status=503)
    pocket_id_gives(OAUTH_TOKEN, NEXT_OAUTH_TOKEN)
    broker_answers("get_json", OK, UNAUTHORIZED, UNAUTHORIZED, OK)
    oauth_client.get_json(PATH)
    oauth_client.get_json(PATH)
    assert bearers() == [TOKEN, OAUTH_TOKEN, NEXT_OAUTH_TOKEN, TOKEN]
    assert fallback_warnings(caplog) == [
        f"{FALLBACK}, as Pocket ID gave no token (OAuth token: Pocket ID answered 503)",
        f"{FALLBACK}, as the broker answered 401 to a new OAuth token",
    ]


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


def test_there_are_no_oauth_settings_by_default():
    unset = Settings.from_env({})
    empty = Settings.from_env(
        {"OAUTH_TOKEN_URL": "", "OAUTH_CLIENT_ID": "", "OAUTH_AUDIENCE": "", "OAUTH_SA_TOKEN_PATH": ""}
    )
    for settings in (unset, empty):
        assert (settings.oauth_token_url, settings.oauth_client_id, settings.oauth_audience) == (None, None, None)
        assert settings.oauth_sa_token_path == DEFAULT_SA_TOKEN_PATH == "/var/run/secrets/tokens/pocket-id"
        assert not settings.broker().has_token


def oauth_env(sa_token_file) -> dict[str, str]:
    return {
        "BROKER_INTERNAL_URL": BASE,
        "OAUTH_TOKEN_URL": TOKEN_URL,
        "OAUTH_CLIENT_ID": CLIENT_ID,
        "OAUTH_AUDIENCE": AUDIENCE,
        "OAUTH_SA_TOKEN_PATH": str(sa_token_file),
    }


@responses.activate
def test_with_the_oauth_settings_the_brokers_client_calls_with_a_token_from_pocket_id(sa_token_file):
    pocket_id_gives(OAUTH_TOKEN)
    broker_answers("get_json", OK)
    settings = Settings.from_env(oauth_env(sa_token_file))
    assert (settings.oauth_token_url, settings.oauth_client_id) == (TOKEN_URL, CLIENT_ID)
    assert (settings.oauth_audience, settings.oauth_sa_token_path) == (AUDIENCE, str(sa_token_file))

    client = settings.broker()
    assert client.has_token
    assert token_requests() == 0  # nothing is read or sent until a call
    assert client.get_json(PATH) == {"ok": True}

    assert bearers() == [OAUTH_TOKEN]
    [asked] = [call.request for call in responses.calls if call.request.url == TOKEN_URL]
    assert dict(parse_qsl(asked.body)) == {
        "grant_type": "client_credentials",
        "client_id": CLIENT_ID,
        "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
        "client_assertion": SA_TOKEN,
        "resource": AUDIENCE,
    }


@responses.activate
def test_with_the_oauth_settings_and_the_shared_token_the_shared_token_is_the_fallback(sa_token_file):
    responses.post(TOKEN_URL, status=503)
    broker_answers("get_json", OK)
    settings = Settings.from_env({**oauth_env(sa_token_file), "INTERNAL_API_TOKEN": TOKEN})
    assert settings.broker().get_json(PATH) == {"ok": True}
    assert bearers() == [TOKEN]
    assert token_requests() == 1


@pytest.mark.parametrize("missing", ["OAUTH_TOKEN_URL", "OAUTH_CLIENT_ID"])
@responses.activate
def test_without_the_token_url_or_the_client_id_the_shared_token_is_used_as_before(sa_token_file, missing):
    broker_answers("get_json", OK)
    env = {**oauth_env(sa_token_file), "INTERNAL_API_TOKEN": TOKEN}
    del env[missing]
    assert Settings.from_env(env).broker().get_json(PATH) == {"ok": True}
    assert bearers() == [TOKEN]
    assert token_requests() == 0

    del env["INTERNAL_API_TOKEN"]
    assert not Settings.from_env(env).broker().has_token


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
    for secret in (TOKEN, DEVICE, BODY_SECRET, BASE, SA_TOKEN, OAUTH_TOKEN, NEXT_OAUTH_TOKEN):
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
def test_falling_back_logs_nothing_secret(production_logging, caplog, oauth_client):
    # Pocket ID refuses, can't be reached, then gives two tokens that the broker refuses.
    responses.post(TOKEN_URL, status=400, json={"error": "invalid_client", "error_description": BODY_SECRET})
    for _ in range(2):  # a failed connection is tried once more
        responses.post(TOKEN_URL, body=requests.ConnectionError(f"couldn't send client_assertion={SA_TOKEN}"))
    pocket_id_gives(OAUTH_TOKEN, NEXT_OAUTH_TOKEN)
    broker_answers("get_json", OK, OK, {"status": 401, "json": {"error": "unauthorized", "detail": BODY_SECRET}})

    assert oauth_client.get_json(PATH) == {"ok": True}
    assert oauth_client.get_json(PATH) == {"ok": True}
    with pytest.raises(InternalApiError) as raised:
        oauth_client.get_json(PATH)
    broker.logger.error("the call failed: %s", raised.value, exc_info=raised.value)

    assert bearers() == [TOKEN, TOKEN, OAUTH_TOKEN, NEXT_OAUTH_TOKEN, TOKEN]
    assert len(fallback_warnings(caplog)) == 3
    assert "trying again with a new OAuth token" in caplog.text  # at debug
    assert_nothing_secret(caplog.text)
    assert_nothing_secret("".join(traceback.format_exception(raised.value)))


@responses.activate
def test_no_token_at_all_logs_nothing_secret_even_with_its_traceback(production_logging, caplog, oauth_only_client):
    responses.post(TOKEN_URL, body=requests.ReadTimeout(f"read timed out after client_assertion={SA_TOKEN}"))
    with pytest.raises(InternalApiError) as raised:
        oauth_only_client.post_json(PATH, {})
    broker.logger.error("the call failed: %s", raised.value, exc_info=raised.value)

    assert "the request failed (ReadTimeout)" in caplog.text
    assert_nothing_secret(caplog.text)
    # Neither the requests error nor the TokenError made of it is chained to it.
    assert_nothing_secret("".join(traceback.format_exception(raised.value)))
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__


@responses.activate
def test_a_failing_call_in_a_provider_is_logged_by_the_runner_without_secrets(production_logging, caplog, client):
    responses.get(URL, status=500, json={"detail": BODY_SECRET})
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    asyncio.run(redis.sadd(keys.subscription("fake"), "one"))
    runner = ProviderRunner(FailingProvider(client), redis)

    assert asyncio.run(runner.run_cycle()) == 0

    assert "couldn't fetch" in caplog.text
    assert_nothing_secret(caplog.text)
