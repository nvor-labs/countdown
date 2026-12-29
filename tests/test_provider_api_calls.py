"""How a provider's calls to its API are counted (countdown_providers.api_calls), against an API on this machine.

Through requests' real sessions and their retries: which exception a call ends in after them is what's counted.
"""

import socket
import threading
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from countdown_providers.api_calls import CallCounter
from countdown_shared.core.http_session import retrying_session

NOW = datetime(2026, 12, 22, 9, 15, tzinfo=UTC)
NEXT_RUN = NOW + timedelta(minutes=5)


class Api:
    """An API that answers each path with its `answers` in turn, the last one from then on: (status, headers)."""

    def __init__(self):
        self.answers = defaultdict(list)
        self.asked = []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                api.asked.append(self.path)
                answers = api.answers[self.path]
                status, headers = answers.pop(0) if len(answers) > 1 else answers[0]
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format, *args):  # noqa: A002 -- the base class's name for it
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def answer(self, *statuses, path="/", **headers):
        named = {name.replace("_", "-"): value for name, value in headers.items()}
        self.answers[path] = [(status, named) for status in statuses]


@pytest.fixture
def api():
    api = Api()
    yield api
    api.server.shutdown()
    api.server.server_close()


@pytest.fixture
def calls():
    return CallCounter(now=lambda: NOW)


def watched(calls, *, retries=None):
    """Return a session that `calls` watches: a plain one, or with `retries` the one most providers have."""
    session = requests.Session() if retries is None else retrying_session(retries=retries, backoff_factor=0)
    session.trust_env = False  # straight to this machine, not through a proxy
    return calls.watch(session)


def counted(calls):
    """Return the counts that aren't 0."""
    counts = calls.counts().model_dump(exclude={"since"})
    return {how: count for how, count in counts.items() if count}


# --- How a call ended ------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "how"),
    [
        (200, "worked"),
        (204, "worked"),
        (304, "worked"),
        (404, "worked"),
        (400, "refused"),
        (401, "refused"),
        (403, "refused"),
        (429, "throttled"),
        (500, "server_error"),
        (503, "server_error"),
    ],
)
def test_a_call_is_counted_by_its_answer(api, calls, status, how):
    api.answer(status)

    assert watched(calls).get(f"{api.url}/").status_code == status

    assert counted(calls) == {how: 1}


def test_a_call_nobody_answers_is_counted_and_still_raises(calls):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        closed = f"http://127.0.0.1:{sock.getsockname()[1]}/"

    with pytest.raises(requests.ConnectionError):
        watched(calls, retries=1).get(closed)

    assert counted(calls) == {"no_answer": 1}


def test_a_redirect_isnt_a_call_of_its_own(api, calls):
    api.answer(302, Location="/there")
    api.answer(200, path="/there")

    watched(calls).get(f"{api.url}/")

    assert api.asked == ["/", "/there"]
    assert counted(calls) == {"worked": 1}


def test_a_503_that_worked_at_the_second_try_is_one_that_worked(api, calls):
    api.answer(503, 200)

    watched(calls, retries=3).get(f"{api.url}/")

    assert api.asked == ["/", "/"]
    assert counted(calls) == {"worked": 1}


def test_a_503_after_every_retry_is_a_server_error(api, calls):
    # The session raises for it, without the answer, rather than return it.
    api.answer(503)

    with pytest.raises(requests.exceptions.RetryError):
        watched(calls, retries=2).get(f"{api.url}/")

    assert len(api.asked) == 3
    assert counted(calls) == {"server_error": 1}


def test_a_429_after_every_retry_is_throttled(api, calls):
    # The providers' session tries a 429 again by itself if it has a Retry-After, and returns the last one.
    api.answer(429, Retry_After="0")

    assert watched(calls, retries=2).get(f"{api.url}/").status_code == 429

    assert len(api.asked) == 3
    assert counted(calls) == {"throttled": 1}


def test_an_api_can_have_its_own_way_to_say_too_many(api):
    calls = CallCounter(is_throttled=lambda response: "X-Slow-Down" in response.headers)
    api.answer(403, X_Slow_Down="1")
    api.answer(403, path="/no-permission")

    watched(calls).get(f"{api.url}/")
    watched(calls).get(f"{api.url}/no-permission")

    assert counted(calls) == {"throttled": 1, "refused": 1}


def test_the_counts_go_on_from_run_to_run(api, calls):
    api.answer(200)
    session = watched(calls)
    for _ in range(3):
        session.get(f"{api.url}/")
        calls.end_run(NOW, NEXT_RUN)

    assert calls.counts().since == NOW
    assert counted(calls) == {"worked": 3}


# --- How the API is after a run --------------------------------------------------


@pytest.fixture
def run(api, calls):
    """Make a run's calls, each answered with one of `statuses`, and return how the API is at its end."""
    session = watched(calls)

    def _run(*statuses, ended=NOW, **headers):
        for status in statuses:
            api.answer(status, **headers)
            session.get(f"{api.url}/")
        return calls.end_run(ended, ended + timedelta(minutes=5))

    return _run


def test_an_api_is_ok_until_a_run_says_otherwise(run):
    assert run() == ("ok", None)


def test_a_run_in_which_every_call_fails_is_failing(run):
    assert run(500, 401) == ("failing", None)


def test_a_run_in_which_some_calls_work_is_ok(run):
    assert run(500, 200, 500) == ("ok", None)


def test_a_run_without_calls_leaves_it_as_it_was(run):
    run(500)
    assert run() == ("failing", None)

    run(200)
    assert run() == ("ok", None)


def test_a_429_with_a_retry_after_is_backing_off_for_that_long(run):
    until = NOW + timedelta(minutes=12)

    assert run(429, Retry_After="720") == ("backing_off", until)
    # A run which makes no calls, or whose calls fail, doesn't change that.
    assert run(ended=NOW + timedelta(minutes=5)) == ("backing_off", until)
    assert run(500, ended=NOW + timedelta(minutes=10)) == ("backing_off", until)

    assert run(200, ended=NOW + timedelta(minutes=15)) == ("ok", None)


@pytest.mark.parametrize("headers", [{}, {"Retry_After": "soon"}, {"Retry_After": "0"}])
def test_a_429_that_doesnt_say_how_long_is_backing_off_until_the_next_run(run, headers):
    assert run(429, **headers) == ("backing_off", NEXT_RUN)
    assert run(500, ended=NEXT_RUN) == ("failing", None)


def test_a_429_that_asks_for_an_absurdly_long_wait_doesnt_fail_the_call(run):
    api, until = run(429, Retry_After="9" * 5000)

    assert api == "backing_off"
    assert until is not None


def test_a_wait_that_has_passed_is_no_longer_backing_off_even_without_calls(run):
    """As it was, but for the wait: an API is never backing off with nothing to wait for."""
    run(200)
    run(429, Retry_After="60")
    assert run(ended=NOW + timedelta(minutes=5)) == ("ok", None)

    run(500, ended=NOW + timedelta(minutes=10))
    run(429, Retry_After="60", ended=NOW + timedelta(minutes=15))
    assert run(ended=NOW + timedelta(minutes=20)) == ("failing", None)


def test_a_call_that_works_ends_the_wait(run):
    """The provider didn't leave the API alone, and it answered."""
    run(429, Retry_After="720")
    assert run(200, ended=NOW + timedelta(minutes=5)) == ("ok", None)

    assert run(429, 200) == ("ok", None)
    assert run(200, 429) == ("backing_off", NEXT_RUN)


def test_a_provider_that_slows_down_by_itself_says_until_when(run, calls):
    calls.wait_until(NOW + timedelta(hours=1))
    assert run() == ("backing_off", NOW + timedelta(hours=1))


def test_what_a_provider_says_itself_counts_over_the_429s_own(api, calls):
    api.answer(429, Retry_After="720")
    watched(calls).get(f"{api.url}/")
    calls.wait_until(NOW + timedelta(hours=1))

    assert calls.end_run(NOW, NEXT_RUN) == ("backing_off", NOW + timedelta(hours=1))
