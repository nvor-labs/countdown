"""The providers' OAuth tokens (countdown_providers.oauth) against a mocked Pocket ID (responses).

What it asks Pocket ID (the form, the ServiceAccount token as the file has it now, the timeouts), how long it keeps an
access token, how every failure becomes TokenError, and that nothing it raises or logs has the ServiceAccount token,
the access token or what Pocket ID answered.
"""

import json
import logging
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qsl

import pytest
import requests
import responses

from countdown_providers import oauth
from countdown_providers.oauth import DEFAULT_SA_TOKEN_PATH, FederatedTokenProvider, TokenError

TOKEN_URL = "https://id.countdown.test/api/oidc/token"
CLIENT_ID = "countdown-provider-music"
AUDIENCE = "https://internal.countdown.test"
SA_TOKEN = "sa-token-from-the-kubelet"
ACCESS_TOKEN = "access-token-from-pocket-id"
NEXT_ACCESS_TOKEN = "the-next-access-token-from-pocket-id"
# Something Pocket ID answered, which mustn't be logged either.
BODY_SECRET = "what-pocket-id-said-about-the-client"

logger = logging.getLogger(__name__)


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
def sa_token_file(tmp_path) -> Path:
    path = tmp_path / "pocket-id"
    path.write_text(SA_TOKEN)
    return path


@pytest.fixture
def provider(sa_token_file, clock) -> FederatedTokenProvider:
    return FederatedTokenProvider(
        TOKEN_URL, CLIENT_ID, AUDIENCE, str(sa_token_file), session=requests.Session(), monotonic=clock
    )


def pocket_id_gives(access_token: str = ACCESS_TOKEN, expires_in: int = 3600) -> None:
    responses.post(TOKEN_URL, json={"access_token": access_token, "token_type": "Bearer", "expires_in": expires_in})


def form(call) -> dict[str, str]:
    """Return the form one request to Pocket ID sent."""
    return dict(parse_qsl(call.request.body, keep_blank_values=True))


# --- What it asks ------------------------------------------------------------------


@responses.activate
def test_it_asks_for_a_token_with_the_service_account_token_as_the_clients_assertion(provider):
    pocket_id_gives()
    assert provider.get_token() == ACCESS_TOKEN
    [call] = responses.calls
    assert form(call) == {
        "grant_type": "client_credentials",
        "client_id": CLIENT_ID,
        "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
        "client_assertion": SA_TOKEN,
        "resource": AUDIENCE,
    }
    assert call.request.headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert "Authorization" not in call.request.headers


@pytest.mark.parametrize("audience", [None, ""])
@responses.activate
def test_without_an_audience_no_resource_is_asked_for(sa_token_file, audience):
    pocket_id_gives()
    provider = FederatedTokenProvider(TOKEN_URL, CLIENT_ID, audience, str(sa_token_file))
    assert provider.get_token() == ACCESS_TOKEN
    assert "resource" not in form(responses.calls[0])


@responses.activate
def test_the_service_account_token_is_read_again_for_every_request(provider, sa_token_file):
    pocket_id_gives()
    pocket_id_gives(NEXT_ACCESS_TOKEN)
    provider.get_token()
    # The kubelet replaces the file before the token in it expires.
    sa_token_file.write_text("sa-token-after-the-kubelet-renewed-it")
    provider.invalidate()
    provider.get_token()
    assertions = [form(call)["client_assertion"] for call in responses.calls]
    assert assertions == [SA_TOKEN, "sa-token-after-the-kubelet-renewed-it"]


@responses.activate
def test_whitespace_around_the_service_account_token_is_dropped(provider, sa_token_file):
    pocket_id_gives()
    sa_token_file.write_text(f"{SA_TOKEN}\n")
    provider.get_token()
    assert form(responses.calls[0])["client_assertion"] == SA_TOKEN


def test_the_service_account_token_is_where_the_cluster_mounts_it_by_default():
    assert DEFAULT_SA_TOKEN_PATH == "/var/run/secrets/tokens/pocket-id"
    assert FederatedTokenProvider(TOKEN_URL, CLIENT_ID)._sa_token_path == Path(DEFAULT_SA_TOKEN_PATH)


def answer(status: int, body: dict) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode()
    return response


class RecordingSession:
    """Stands in for a requests.Session: records what it was asked to post and answers a token."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    def post(self, url, **kwargs):
        self.sent.append({"url": url, **kwargs})
        return answer(200, {"access_token": ACCESS_TOKEN, "expires_in": 3600})


def test_the_request_has_explicit_timeouts_and_never_follows_a_redirect(sa_token_file):
    session = RecordingSession()
    provider = FederatedTokenProvider(TOKEN_URL, CLIENT_ID, AUDIENCE, str(sa_token_file), session=session)
    provider.get_token()
    [sent] = session.sent
    assert sent["url"] == TOKEN_URL
    assert sent["timeout"] == (3, 10)
    assert sent["allow_redirects"] is False


@responses.activate
def test_a_redirect_is_a_failure_and_the_service_account_token_goes_nowhere_else(provider):
    elsewhere = "https://elsewhere.test/token"
    responses.post(TOKEN_URL, status=307, headers={"Location": elsewhere})
    responses.post(elsewhere, json={"access_token": ACCESS_TOKEN, "expires_in": 3600})
    with pytest.raises(TokenError, match="answered 307"):
        provider.get_token()
    assert [call.request.url for call in responses.calls] == [TOKEN_URL]


# --- Keeping the token -------------------------------------------------------------


@responses.activate
def test_the_access_token_is_kept_between_calls(provider):
    pocket_id_gives()
    assert [provider.get_token() for _ in range(3)] == [ACCESS_TOKEN] * 3
    assert len(responses.calls) == 1


@responses.activate
def test_a_new_one_is_fetched_a_minute_before_it_expires(provider, clock):
    pocket_id_gives(expires_in=3600)
    pocket_id_gives(NEXT_ACCESS_TOKEN, expires_in=3600)
    assert provider.get_token() == ACCESS_TOKEN
    clock.advance(3539)
    assert provider.get_token() == ACCESS_TOKEN
    assert len(responses.calls) == 1
    clock.advance(1)
    assert provider.get_token() == NEXT_ACCESS_TOKEN
    assert len(responses.calls) == 2
    # And the new one is kept for its own hour.
    clock.advance(3539)
    assert provider.get_token() == NEXT_ACCESS_TOKEN
    assert len(responses.calls) == 2


@responses.activate
def test_its_life_is_counted_from_before_the_request(provider, clock):
    def slow_pocket_id(request):
        clock.advance(8)
        return 200, {}, json.dumps({"access_token": ACCESS_TOKEN, "expires_in": 3600})

    responses.add_callback(responses.POST, TOKEN_URL, callback=slow_pocket_id)
    provider.get_token()
    # 3540 s after it asked, which is 3532 s after the answer came.
    clock.advance(3531)
    provider.get_token()
    assert len(responses.calls) == 1
    clock.advance(1)
    provider.get_token()
    assert len(responses.calls) == 2


@responses.activate
def test_invalidate_forgets_the_kept_token(provider):
    pocket_id_gives()
    pocket_id_gives(NEXT_ACCESS_TOKEN)
    assert provider.get_token() == ACCESS_TOKEN
    provider.invalidate()
    assert provider.get_token() == NEXT_ACCESS_TOKEN
    assert len(responses.calls) == 2


def test_invalidate_with_nothing_kept_does_nothing(provider):
    provider.invalidate()


@pytest.mark.parametrize(
    "life", [{"expires_in": 60}, {"expires_in": 5}, {"expires_in": "3600"}, {"expires_in": None}, {}]
)
@responses.activate
def test_a_token_about_to_expire_or_that_doesnt_say_is_used_once_and_not_kept(provider, life):
    responses.post(TOKEN_URL, json={"access_token": ACCESS_TOKEN, **life})
    assert provider.get_token() == ACCESS_TOKEN
    assert provider.get_token() == ACCESS_TOKEN
    assert len(responses.calls) == 2


class SlowSession:
    """Answers a token after a moment, so threads that ask at once would overlap; counts the requests."""

    def __init__(self) -> None:
        self.requests = 0

    def post(self, url, **kwargs):
        self.requests += 1
        time.sleep(0.05)
        return answer(200, {"access_token": ACCESS_TOKEN, "expires_in": 3600})


def test_threads_asking_at_once_make_one_request(sa_token_file):
    session = SlowSession()
    provider = FederatedTokenProvider(TOKEN_URL, CLIENT_ID, AUDIENCE, str(sa_token_file), session=session)
    threads = 8
    together = threading.Barrier(threads, timeout=10)

    def ask(_: int) -> str:
        together.wait()
        return provider.get_token()

    with ThreadPoolExecutor(max_workers=threads) as pool:
        tokens = list(pool.map(ask, range(threads)))

    assert tokens == [ACCESS_TOKEN] * threads
    assert session.requests == 1


# --- Failures ----------------------------------------------------------------------


@responses.activate
def test_a_missing_service_account_token_is_a_token_error_and_nothing_is_sent(tmp_path):
    provider = FederatedTokenProvider(TOKEN_URL, CLIENT_ID, AUDIENCE, str(tmp_path / "not-mounted"))
    with pytest.raises(TokenError, match=r"couldn't read the ServiceAccount token \(FileNotFoundError\)"):
        provider.get_token()
    assert len(responses.calls) == 0


@responses.activate
def test_a_service_account_token_that_isnt_text_is_a_token_error(provider, sa_token_file):
    sa_token_file.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(TokenError, match=r"couldn't read the ServiceAccount token \(UnicodeDecodeError\)"):
        provider.get_token()
    assert len(responses.calls) == 0


@pytest.mark.parametrize("content", ["", " \n"])
@responses.activate
def test_an_empty_service_account_token_is_a_token_error_and_nothing_is_sent(provider, sa_token_file, content):
    sa_token_file.write_text(content)
    with pytest.raises(TokenError, match="the ServiceAccount token is empty"):
        provider.get_token()
    assert len(responses.calls) == 0


@pytest.mark.parametrize("status", [400, 401, 403, 404, 429, 500, 503])
@responses.activate
def test_a_refusal_is_a_token_error_with_the_status_and_isnt_tried_again(provider, status):
    responses.post(TOKEN_URL, status=status, json={"error": "invalid_client", "error_description": BODY_SECRET})
    with pytest.raises(TokenError) as raised:
        provider.get_token()
    assert str(raised.value) == f"OAuth token: Pocket ID answered {status}"
    assert len(responses.calls) == 1


@responses.activate
def test_a_connection_that_fails_is_tried_once_more(provider):
    responses.post(TOKEN_URL, body=requests.ConnectionError("reset"))
    pocket_id_gives()
    assert provider.get_token() == ACCESS_TOKEN
    first, second = responses.calls
    assert form(first) == form(second)


@pytest.mark.parametrize(
    ("error", "tries"),
    [
        (requests.ConnectionError("refused"), 2),
        # Each has taken seconds already, with other threads waiting for the token.
        (requests.ConnectTimeout("timed out"), 1),
        (requests.ReadTimeout("timed out"), 1),
    ],
)
@responses.activate
def test_an_unreachable_pocket_id_is_a_token_error(provider, error, tries):
    responses.post(TOKEN_URL, body=error)
    with pytest.raises(TokenError) as raised:
        provider.get_token()
    assert str(raised.value) == f"OAuth token: the request failed ({type(error).__name__})"
    assert len(responses.calls) == tries


@pytest.mark.parametrize(
    "body",
    [
        {"body": "<html>Pocket ID</html>"},
        {"json": [ACCESS_TOKEN]},
        {"json": {"token_type": "Bearer", "expires_in": 3600}},
        {"json": {"access_token": "", "expires_in": 3600}},
        {"json": {"access_token": 42, "expires_in": 3600}},
        {"json": {"access_token": None, "expires_in": 3600}},
    ],
)
@responses.activate
def test_a_200_without_an_access_token_is_a_token_error(provider, body):
    responses.post(TOKEN_URL, **body)
    with pytest.raises(TokenError, match="answered 200 without an access token"):
        provider.get_token()


@responses.activate
def test_a_failure_isnt_remembered(provider):
    responses.post(TOKEN_URL, status=503)
    pocket_id_gives()
    with pytest.raises(TokenError):
        provider.get_token()
    assert provider.get_token() == ACCESS_TOKEN
    assert len(responses.calls) == 2


@responses.activate
def test_an_expired_token_isnt_given_out_when_no_new_one_can_be_had(provider, clock):
    pocket_id_gives()
    responses.post(TOKEN_URL, status=503)
    pocket_id_gives(NEXT_ACCESS_TOKEN)
    assert provider.get_token() == ACCESS_TOKEN
    clock.advance(3600)
    with pytest.raises(TokenError):
        provider.get_token()
    assert provider.get_token() == NEXT_ACCESS_TOKEN


# --- Logs --------------------------------------------------------------------------


def assert_nothing_secret(text: str) -> None:
    for secret in (SA_TOKEN, ACCESS_TOKEN, BODY_SECRET):
        assert secret not in text, f"{secret!r} is in:\n{text}"


@responses.activate
def test_nothing_raised_or_logged_has_a_token_or_what_pocket_id_answered(provider, caplog):
    caplog.set_level(logging.DEBUG)
    pocket_id_gives()
    responses.post(TOKEN_URL, status=400, json={"error": "invalid_client", "error_description": BODY_SECRET})
    for _ in range(2):  # a failed connection is tried once more
        responses.post(TOKEN_URL, body=requests.ConnectionError(f"couldn't send client_assertion={SA_TOKEN}"))
    responses.post(TOKEN_URL, body=requests.ReadTimeout(f"read timed out after client_assertion={SA_TOKEN}"))
    responses.post(TOKEN_URL, json={"token": ACCESS_TOKEN, "note": BODY_SECRET})

    assert provider.get_token() == ACCESS_TOKEN
    assert not [record for record in caplog.records if record.name == oauth.__name__]
    errors = []
    for _ in range(4):
        provider.invalidate()
        with pytest.raises(TokenError) as raised:
            provider.get_token()
        errors.append(raised.value)
        # A caller that logs the error itself, traceback and all.
        logger.error("no token: %s", raised.value, exc_info=raised.value)

    assert caplog.text.count("Traceback") == 4
    assert_nothing_secret(caplog.text)
    for error in errors:
        # The requests error it stands for, whose text can quote what was sent, isn't chained to it.
        assert_nothing_secret("".join(traceback.format_exception(error)))
        assert_nothing_secret(repr(error))
