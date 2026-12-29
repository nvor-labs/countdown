"""The developer provider's GitHub, its release graphs and its AI plans: GitHub faked, Redis faked (fakeredis).

Ported from countdown-server's tests/clients/test_github.py, test_workflow_graph.py, test_ai_plans.py and
tests/services/test_developer.py, whose code moved here with the provider (countdown_providers.developer).
"""

import hashlib
import json
import logging
from datetime import UTC, date, datetime, timedelta
from unittest.mock import Mock, patch

import fakeredis
import pytest
import redis
import requests
import responses

from countdown_api import models
from countdown_providers.developer import ai_plans, github, workflow_graph
from countdown_providers.developer import main as developer
from countdown_shared.store import keys

RECENT = (datetime.now(UTC) - timedelta(days=1)).isoformat()
STALE = (datetime.now(UTC) - timedelta(days=90)).isoformat()


def _response(json_data, status_code=200):
    response = Mock()
    response.ok = status_code < 400
    response.status_code = status_code
    response.json.return_value = json_data
    response.text = json.dumps(json_data)
    response.headers = {}
    response.raise_for_status = Mock()
    if not response.ok:
        response.raise_for_status.side_effect = requests.HTTPError(f"{status_code}")
    return response


def _repo(name, pushed_at=RECENT, *, archived=False):
    return {
        "name": name,
        "full_name": f"nvorkinn/{name}",
        "default_branch": "main",
        "pushed_at": pushed_at,
        "archived": archived,
    }


REPOS = [_repo("countdown"), _repo("countdown-server"), _repo("old-thing", STALE), _repo("attic", archived=True)]
RUNS = {
    # One workflow failing, the other's latest passing, though it failed before.
    "nvorkinn/countdown-server": [
        {"workflow_id": 1, "conclusion": "success"},
        {"workflow_id": 2, "conclusion": "failure"},
        {"workflow_id": 1, "conclusion": "failure"},
    ],
    "nvorkinn/countdown": [{"workflow_id": 1, "conclusion": "success"}, {"workflow_id": 1, "conclusion": "failure"}],
}


def _github(url, params=None, timeout=None, headers=None):
    params = params or {}
    if url.endswith("/user"):
        return _response({"login": "nvorkinn"})
    if url.endswith("/user/repos"):
        return _response(REPOS if params["page"] == 1 else [])
    if url.endswith("/search/issues"):
        return _response({"total_count": 3 if "author:nvorkinn" in params["q"] else 1})
    if url.endswith("/actions/runs") and "created" in params:
        return _response({"workflow_runs": []})
    if "/actions/runs" in url:
        full_name = url.split("/repos/")[1].split("/actions")[0]
        assert params["branch"] == "main"
        return _response({"workflow_runs": RUNS[full_name]})
    raise AssertionError(url)


def test_summary():
    with patch("requests.Session.get", side_effect=_github) as get:
        summary = github.summary("github_pat_abc")

    assert summary == {
        "login": "nvorkinn",
        "repos": 3,
        "open_prs": 3,
        "review_requests": 1,
        "failing": ["countdown-server"],
        "releases": [],
    }
    # The stale repo's builds aren't asked about.
    assert not any("old-thing" in call.args[0] for call in get.call_args_list)


def test_summary_revalidates_what_it_read_last_time():
    cache = fakeredis.FakeRedis()

    def first(url, params=None, timeout=None, headers=None):
        response = _github(url, params, timeout, headers)
        response.headers = {"ETag": f'"{url}"'}
        return response

    def unchanged(url, params=None, timeout=None, headers=None):
        assert (headers or {})["If-None-Match"] == f'"{url}"'
        return _response(None, 304)

    # One clock for both polls: the releases' call asks for the runs since a time to the second, so a second ticking
    # over between the polls would make it a call the cache hasn't seen.
    with patch("countdown_providers.developer.github.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime.now(UTC)
        with patch("requests.Session.get", side_effect=first):
            before = github.summary("github_pat_abc", cache)
        with patch("requests.Session.get", side_effect=unchanged):
            assert github.summary("github_pat_abc", cache) == before


def test_summary_sends_the_token():
    session = github._session("github_pat_abc")

    assert session.headers["Authorization"] == "Bearer github_pat_abc"


def test_summary_raises_when_github_refuses_the_token():
    with (
        patch("requests.Session.get", return_value=_response({}, 401)),
        pytest.raises(requests.HTTPError),
    ):
        github.summary("expired")


def test_copilot_premium_requests_adds_up_this_months_usage():
    usage = {"usageItems": [{"grossQuantity": 200, "model": "GPT-5"}, {"grossQuantity": 12.0, "model": "Claude"}]}

    with patch("requests.Session.get", return_value=_response(usage)) as get:
        assert github.copilot_premium_requests("github_pat_abc", "nvorkinn") == 212

    assert get.call_args.args[0].endswith("/users/nvorkinn/settings/billing/premium_request/usage")


def test_copilot_premium_requests_is_none_when_github_wont_say():
    with patch("requests.Session.get", return_value=_response({}, 403)):
        assert github.copilot_premium_requests("github_pat_abc", "nvorkinn") is None


WORKFLOW = """
jobs:
  tag:
    runs-on: ubuntu-latest
  images:
    name: image ${{ matrix.image }}
    needs: tag
    strategy:
      matrix:
        include: [{image: broker}, {image: caddy}]
  deploy:
    needs: [tag, images]
    environment: production
"""
NOW = datetime.now(UTC)


def _release_run(run_id=7, *, status="in_progress", conclusion=None, name="Release", updated=NOW, **fields):
    return {
        "id": run_id,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "event": "push",
        "head_branch": "v1.27.0",
        "head_sha": "abc123",
        "path": ".github/workflows/release.yml",
        "run_number": 47,
        "run_started_at": (NOW - timedelta(minutes=4)).isoformat(),
        "updated_at": updated.isoformat(),
    } | fields


def _releasing(runs, *, workflow=WORKFLOW, jobs=None):
    """Fake a GitHub with `runs` in countdown-server's last hours, and the given workflow file and jobs for run 7."""
    jobs = (
        jobs
        if jobs is not None
        else [
            {"name": "tag", "status": "completed", "conclusion": "success"},
            {"name": "image broker", "status": "in_progress", "conclusion": None},
        ]
    )

    def get(url, params=None, timeout=None, headers=None):
        params = params or {}
        if url.endswith("/actions/runs") and "created" in params:
            return _response({"workflow_runs": runs if "countdown-server" in url else []})
        if url.endswith("/actions/runs/7/jobs"):
            return _response({"jobs": jobs})
        if "/contents/" in url:
            assert url.endswith("/repos/nvorkinn/countdown-server/contents/.github/workflows/release.yml")
            assert params == {"ref": "abc123"}
            assert headers == {"Accept": "application/vnd.github.raw+json"}
            if workflow is None:
                return _response({}, 404)
            response = _response({})
            response.text = workflow
            return response
        return _github(url, params, timeout)

    return get


def test_summary_has_a_running_release_with_its_jobs_as_a_graph():
    runs = [_release_run(8, name="CI"), _release_run()]

    with patch("requests.Session.get", side_effect=_releasing(runs)) as get:
        (release,) = github.summary("github_pat_abc")["releases"]

    assert release == {
        "repo": "countdown-server",
        "title": "v1.27.0",
        "state": "running",
        "started": runs[1]["run_started_at"],
        "finished": None,
        "jobs": [
            {"key": "tag", "name": "tag", "state": "done", "needs": [], "done": None, "total": None},
            {"key": "images", "name": "images", "state": "running", "needs": ["tag"], "done": 0, "total": 2},
            {
                "key": "deploy",
                "name": "deploy",
                "state": "queued",
                "needs": ["tag", "images"],
                "done": None,
                "total": None,
            },
        ],
    }
    created = next(
        call.kwargs["params"]["created"] for call in get.call_args_list if "created" in call.kwargs["params"]
    )
    assert created.startswith(">=")


def test_a_release_started_by_hand_is_called_by_its_run_number():
    runs = [_release_run(event="workflow_dispatch", head_branch="main")]

    with patch("requests.Session.get", side_effect=_releasing(runs)):
        (release,) = github.summary("github_pat_abc")["releases"]

    assert release["title"] == "#47"


def test_a_finished_release_shows_for_a_minute_then_not():
    # From the time now, not NOW: that's taken when the module is imported, which under xdist can be long enough
    # before this runs to push a run finished "50 seconds ago" past the minute.
    now = datetime.now(UTC)
    just = _release_run(status="completed", conclusion="success", updated=now - github.SHOWN_AFTER / 2)
    earlier = _release_run(status="completed", conclusion="failure", updated=now - 2 * github.SHOWN_AFTER)

    with patch("requests.Session.get", side_effect=_releasing([just])):
        (release,) = github.summary("github_pat_abc")["releases"]
    with patch("requests.Session.get", side_effect=_releasing([earlier])):
        assert github.summary("github_pat_abc")["releases"] == []

    assert (release["state"], release["finished"]) == ("done", just["updated_at"])


def test_without_the_workflow_file_the_release_still_shows_its_jobs():
    with patch("requests.Session.get", side_effect=_releasing([_release_run()], workflow=None)):
        (release,) = github.summary("github_pat_abc")["releases"]

    assert [(job["key"], job["needs"]) for job in release["jobs"]] == [("tag", []), ("image broker", [])]


def test_a_release_that_cant_be_read_is_left_out_and_the_rest_still_shows(caplog):
    def jobs_refused(url, params=None, timeout=None, headers=None):
        if url.endswith("/jobs"):
            return _response({}, 403)
        return _releasing([_release_run()])(url, params, timeout, headers)

    with patch("requests.Session.get", side_effect=jobs_refused):
        summary = github.summary("github_pat_abc")

    assert summary["releases"] == []
    assert summary["failing"] == ["countdown-server"]
    assert "Couldn't read a repo's release" in caplog.text
    assert "countdown-server" not in caplog.text


def _http_error(status, headers=None, text=""):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers or {})
    response._content = text.encode()
    return requests.HTTPError(f"{status}", response=response)


@pytest.mark.parametrize(
    ("error", "wait"),
    [
        (_http_error(429, {"Retry-After": "30"}), 30),
        (_http_error(403, {"Retry-After": "0"}), 1),
        (_http_error(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1000600"}), 600),
        (_http_error(429), github.DEFAULT_BACKOFF_S),
        (_http_error(403, text='{"message": "You have exceeded a secondary rate limit."}'), github.DEFAULT_BACKOFF_S),
        (_http_error(403, text='{"message": "Resource not accessible by personal access token"}'), None),
        (_http_error(403, {"X-RateLimit-Remaining": "4999", "X-RateLimit-Reset": "1000600"}), None),
        (_http_error(401), None),
        (_http_error(502, {"Retry-After": "30"}), None),
        (requests.ConnectionError("down"), None),
        (requests.HTTPError("no response"), None),
    ],
)
def test_rate_limit_wait(error, wait):
    assert github.rate_limit_wait(error, now=1_000_000) == wait


def _limited(*_args, **_kwargs):
    response = Mock()
    response.ok = False
    response.raise_for_status = Mock(side_effect=_http_error(429, {"Retry-After": "30"}))
    return response


def test_copilot_premium_requests_raises_a_rate_limit():
    with patch("requests.Session.get", side_effect=_limited), pytest.raises(requests.HTTPError):
        github.copilot_premium_requests("github_pat_abc", "nvorkinn")


def test_a_rate_limit_reading_a_release_is_raised_not_left_out():
    """Every call after it would fail too: the panel would lose its releases (and the screen its pace) for nothing."""

    def answer(url, params=None, timeout=None, headers=None):
        if url.endswith("/actions/runs") and "created" in (params or {}):
            return _limited()
        return _github(url, params, timeout, headers)

    with patch("requests.Session.get", side_effect=answer), pytest.raises(requests.HTTPError):
        github.summary("github_pat_abc")


def test_a_rate_limit_reading_the_workflow_file_is_raised():
    run = {"path": ".github/workflows/release.yml", "head_sha": "abc"}

    with patch("requests.Session.get", side_effect=_limited), pytest.raises(requests.HTTPError):
        github._workflow_jobs(github.Api("github_pat_abc"), REPOS[0], run)


@responses.activate
def test_etags_are_kept_an_hour_and_scoped_to_the_token():
    cache = fakeredis.FakeRedis()
    responses.get(f"{github.API_URL}/user", json={"login": "alice"}, headers={"ETag": '"first"'})
    responses.get(f"{github.API_URL}/user", status=304)
    responses.get(f"{github.API_URL}/user", json={"login": "bob"}, headers={"ETag": '"other"'})
    first, second, other = github.Api("alice-pat", cache), github.Api("alice-pat", cache), github.Api("bob-pat", cache)
    try:
        assert first.get("/user") == {"login": "alice"}
        assert second.get("/user") == {"login": "alice"}
        assert other.get("/user") == {"login": "bob"}
        assert responses.calls[1].request.headers["If-None-Match"] == '"first"'
        assert "If-None-Match" not in responses.calls[2].request.headers
        assert all(0 < cache.ttl(key) <= keys.GITHUB_ETAG_TTL_S for key in cache.scan_iter())
    finally:
        for api in (first, second, other):
            api.close()


@responses.activate
def test_etags_are_kept_under_the_contracts_key_as_its_model():
    cache = fakeredis.FakeRedis()
    responses.get(f"{github.API_URL}/user", json={"login": "alice"}, headers={"ETag": '"first"'})
    api = github.Api("alice-pat", cache)
    try:
        api.get("/user")
    finally:
        api.close()
    # The request's identity: the token's hash, the path, its parameters and whether the raw file was asked for.
    identity = json.dumps([hashlib.sha256(b"alice-pat").hexdigest(), "/user", {}, False], sort_keys=True)
    key = keys.github_etag(hashlib.sha256(identity.encode()).hexdigest())
    assert key.startswith("v1:github-etag:")
    assert [name.decode() for name in cache.scan_iter()] == [key]
    stored = models.GitHubEtag.model_validate_json(cache.get(key))
    assert (stored.etag, json.loads(stored.text)) == ('"first"', {"login": "alice"})
    assert 0 < cache.ttl(key) <= keys.GITHUB_ETAG_TTL_S == 3600


@responses.activate
def test_the_etag_cache_never_hides_an_upstream_error():
    cache = fakeredis.FakeRedis()
    responses.get(f"{github.API_URL}/user", json={"login": "alice"}, headers={"ETag": '"first"'})
    responses.get(f"{github.API_URL}/user", status=403)
    api = github.Api("test-pat", cache)
    try:
        api.get("/user")
        with pytest.raises(requests.HTTPError):
            api.get("/user")
    finally:
        api.close()


@responses.activate
def test_a_redis_that_fails_only_costs_the_cache():
    cache = Mock()
    cache.get.side_effect = cache.set.side_effect = redis.RedisError("down")
    responses.get(f"{github.API_URL}/user", json={"login": "alice"}, headers={"ETag": '"first"'})
    api = github.Api("test-pat", cache)
    try:
        assert api.get("/user") == {"login": "alice"}
    finally:
        api.close()


@responses.activate
def test_unexpected_shapes_are_refused():
    responses.get(f"{github.API_URL}/user", json=[])
    responses.get(f"{github.API_URL}/user/repos", json={"not": "a list"})
    api = github.Api("test-pat")
    try:
        with pytest.raises(github.UnexpectedResponseError, match="unexpected response shape"):
            api.get("/user")
        with pytest.raises(github.UnexpectedResponseError, match="unexpected list response"):
            api.pages("/user/repos")
    finally:
        api.close()


# The release graph (workflow_graph).


# The shapes the real release workflows have: plain jobs, a static matrix named from its values, a matrix crossed
# with an include, a reusable workflow, and needs as a string or a list.
GRAPH_WORKFLOW = """
name: Release
on:
  push:
    tags: ["v*"]
jobs:
  tag:
    runs-on: ubuntu-latest
  images:
    name: image ${{ matrix.image }}
    needs: tag
    strategy:
      matrix:
        include:
          - image: broker
          - image: caddy
  build:
    name: build ${{ matrix.image }} (${{ matrix.platform }})
    needs: [tag]
    strategy:
      matrix:
        image: [server, providers]
        platform: [linux/amd64, linux/arm64]
        include:
          - platform: linux/arm64
            runner: ubuntu-24.04-arm
  deploy:
    name: ${{ matrix.environment }}
    needs: [tag, images, build]
    strategy:
      matrix:
        include:
          - environment: deploy-caddy
          - environment: deploy-config
  terraform:
    needs: deploy
    uses: ./.github/workflows/terraform.yml
"""


def _job_run(name, status="completed", conclusion="success"):
    return {"name": name, "status": status, "conclusion": conclusion}


def _by_key(nodes):
    return {node["key"]: node for node in nodes}


def test_workflow_jobs_reads_each_jobs_needs_and_the_names_its_runs_get():
    jobs = {job.key: job for job in workflow_graph.workflow_jobs(GRAPH_WORKFLOW)}

    assert list(jobs) == ["tag", "images", "build", "deploy", "terraform"]
    assert jobs["images"].needs == ("tag",)
    assert jobs["deploy"].needs == ("tag", "images", "build")
    assert jobs["images"].names == {"image broker", "image caddy"}
    assert jobs["build"].names == {
        "build server (linux/amd64)",
        "build server (linux/arm64)",
        "build providers (linux/amd64)",
        "build providers (linux/arm64)",
    }
    assert jobs["build"].size == 4
    assert jobs["deploy"].names == {"deploy-caddy", "deploy-config"}


def test_a_job_named_at_run_time_is_called_by_its_id_and_a_static_name_is_kept():
    jobs = workflow_graph.workflow_jobs(
        "jobs:\n  lint:\n    name: Lint and format\n  deploy:\n    name: ${{ inputs.env }}\n"
    )

    assert [job.label for job in jobs] == ["Lint and format", "deploy"]


def test_a_matrix_include_that_fits_no_combination_is_one_of_its_own_and_exclude_drops_one():
    matrix = {
        "python": ["3.13", "3.14"],
        "os": ["linux", "mac"],
        "exclude": [{"python": "3.13", "os": "mac"}],
        "include": [{"python": "3.15", "os": "linux"}],
    }

    combos = workflow_graph._combinations(matrix)

    assert combos is not None
    assert len(combos) == 4
    assert {"python": "3.15", "os": "linux"} in combos
    assert {"python": "3.13", "os": "mac"} not in combos


def test_a_matrix_from_an_expression_has_no_size_and_its_runs_are_matched_by_pattern():
    jobs = workflow_graph.workflow_jobs(
        "jobs:\n  test:\n    strategy:\n      matrix: ${{ fromJSON(needs.x.outputs.m) }}\n"
    )
    nodes = workflow_graph.nodes(
        jobs, [_job_run("test (3.14, linux)"), _job_run("test (3.13, linux)", "in_progress", None)]
    )

    assert jobs[0].size is None
    assert nodes == [
        {
            "key": "test",
            "name": "test",
            "state": "running",
            "needs": [],
            "done": 1,
            "total": 2,
        }
    ]


def test_nodes_give_each_job_its_runs_state_in_the_files_order():
    runs = [
        _job_run("tag"),
        _job_run("image broker"),
        _job_run("image caddy", "in_progress", None),
        _job_run("build server (linux/amd64)"),
        _job_run("build server (linux/arm64)", "completed", "failure"),
        _job_run("deploy-caddy", "waiting", None),
        _job_run("terraform / plan", "queued", None),
    ]

    nodes = _by_key(workflow_graph.nodes(workflow_graph.workflow_jobs(GRAPH_WORKFLOW), runs))

    assert list(nodes) == ["tag", "images", "build", "deploy", "terraform"]
    assert nodes["tag"] == {"key": "tag", "name": "tag", "state": "done", "needs": [], "done": None, "total": None}
    assert (nodes["images"]["state"], nodes["images"]["done"], nodes["images"]["total"]) == ("running", 1, 2)
    # A failure beats the rest of a matrix still going, and the count covers the jobs not started yet.
    assert (nodes["build"]["state"], nodes["build"]["done"], nodes["build"]["total"]) == ("failed", 2, 4)
    assert (nodes["deploy"]["state"], nodes["deploy"]["done"], nodes["deploy"]["total"]) == ("approve", 0, 2)
    # One job of a reusable workflow so far: no count yet.
    assert (nodes["terraform"]["state"], nodes["terraform"]["total"]) == ("queued", None)


def test_a_job_with_no_runs_yet_is_queued_and_a_job_all_skipped_is_skipped():
    jobs = workflow_graph.workflow_jobs(GRAPH_WORKFLOW)

    nodes = _by_key(workflow_graph.nodes(jobs, [_job_run("tag", "completed", "skipped")]))

    assert nodes["tag"]["state"] == "skipped"
    assert nodes["images"]["state"] == "queued"
    assert (nodes["images"]["done"], nodes["images"]["total"]) == (0, 2)


def test_a_matrix_is_not_done_while_known_jobs_have_not_started():
    jobs = workflow_graph.workflow_jobs(GRAPH_WORKFLOW)
    nodes = _by_key(workflow_graph.nodes(jobs, [_job_run("image broker")]))
    assert (nodes["images"]["state"], nodes["images"]["done"], nodes["images"]["total"]) == ("running", 1, 2)


def test_a_run_the_file_doesnt_name_is_a_node_of_its_own():
    nodes = workflow_graph.nodes(
        workflow_graph.workflow_jobs(GRAPH_WORKFLOW), [_job_run("cleanup", "in_progress", None)]
    )

    assert nodes[-1] == {
        "key": "cleanup",
        "name": "cleanup",
        "state": "running",
        "needs": [],
        "done": None,
        "total": None,
    }


def test_without_the_workflow_file_each_run_is_a_node_with_no_lines():
    nodes = workflow_graph.nodes([], [_job_run("tag"), _job_run("package", "in_progress", None)])

    assert [(node["key"], node["state"], node["needs"]) for node in nodes] == [
        ("tag", "done", []),
        ("package", "running", []),
    ]


@pytest.mark.parametrize("text", ["jobs: [", "name: no jobs\n", "- a list\n"])
def test_a_file_that_isnt_a_workflow_raises_value_error(text):
    with pytest.raises(ValueError, match=r"not YAML|no jobs"):
        workflow_graph.workflow_jobs(text)


@pytest.mark.parametrize(
    ("status", "conclusion", "state"),
    [
        ("in_progress", None, "running"),
        ("waiting", None, "running"),
        ("completed", "success", "done"),
        ("completed", "failure", "failed"),
        ("completed", "cancelled", "failed"),
    ],
)
def test_run_state(status, conclusion, state):
    assert workflow_graph.run_state({"status": status, "conclusion": conclusion}) == state


def test_a_matrix_with_a_value_from_an_expression_has_no_size():
    jobs = workflow_graph.workflow_jobs(
        "jobs:\n  build:\n    strategy:\n      matrix:\n        image: ${{ fromJSON(needs.x.outputs.images) }}\n"
    )

    assert (jobs[0].size, jobs[0].names) == (None, None)


def test_a_name_that_needs_more_than_the_matrix_is_matched_by_pattern():
    text = """
jobs:
  deploy:
    name: deploy ${{ needs.tag.outputs.value }} to ${{ matrix.env }}
    strategy:
      matrix:
        env: [staging, production]
"""
    jobs = workflow_graph.workflow_jobs(text)
    nodes = workflow_graph.nodes(jobs, [_job_run("deploy v1.2.3 to staging")])

    assert jobs[0].names is None
    assert (nodes[0]["key"], nodes[0]["done"], nodes[0]["total"]) == ("deploy", 1, 2)


# The AI plans.


@pytest.mark.parametrize(
    ("today", "day", "renews"),
    [
        (date(2026, 10, 17), 22, date(2026, 10, 22)),
        (date(2026, 10, 22), 22, date(2026, 10, 22)),  # today counts
        (date(2026, 10, 23), 22, date(2026, 11, 22)),
        (date(2026, 12, 17), 3, date(2027, 1, 3)),
        (date(2026, 2, 10), 31, date(2026, 2, 28)),  # a short month renews on its last day
        (date(2026, 3, 1), 31, date(2026, 3, 31)),
    ],
)
def test_next_renewal(today, day, renews):
    assert ai_plans.next_renewal(today, day) == renews


def test_copilot_resets_on_the_first_and_comes_first():
    plans = ai_plans.plans(date(2026, 10, 17), 212, has_copilot=True)

    assert plans[0] == {"name": "Copilot", "plan": "Pro", "renews": "2026-11-01", "used": 212, "limit": 300}
    assert [plan["name"] for plan in plans] == ["Copilot", "Claude", "Gemini"]


def test_copilot_without_its_usage_has_no_limit_either():
    (copilot, *_) = ai_plans.plans(date(2026, 10, 17), None, has_copilot=True)

    assert (copilot["used"], copilot["limit"]) == (None, None)


def test_the_placeholders_renew_on_their_day():
    plans = ai_plans.plans(date(2026, 10, 17), None, has_copilot=False)

    assert plans == [
        {"name": "Claude", "plan": "Max", "renews": "2026-11-03", "used": None, "limit": None},
        {"name": "Gemini", "plan": "AI Pro", "renews": "2026-10-22", "used": None, "limit": None},
    ]


# The panel's data (snapshot), which the provider writes to the store.


SUMMARY = {"login": "nvorkinn", "repos": 9, "open_prs": 3, "review_requests": 1, "failing": ["countdown-server"]}
TODAY = date(2026, 10, 18)


def test_without_a_token_only_the_placeholder_plans_and_github_is_not_asked():
    with patch("countdown_providers.developer.github.summary") as summary:
        answer = developer.snapshot(None, TODAY)

    summary.assert_not_called()
    assert answer["github"] is None
    assert [plan["name"] for plan in answer["plans"]] == ["Claude", "Gemini"]


def test_with_a_token_github_and_copilot_too():
    with (
        patch("countdown_providers.developer.github.summary", return_value=SUMMARY) as summary,
        patch("countdown_providers.developer.github.copilot_premium_requests", return_value=212) as copilot,
    ):
        answer = developer.snapshot("github_pat_abc", TODAY)

    summary.assert_called_once_with("github_pat_abc", None, None)
    copilot.assert_called_once_with("github_pat_abc", "nvorkinn", None)
    assert answer["github"] == SUMMARY
    assert [plan["name"] for plan in answer["plans"]] == ["Copilot", "Claude", "Gemini"]
    assert (answer["plans"][0]["used"], answer["plans"][0]["limit"]) == (212, 300)
    # The plans renew from the day given, not the clock's.
    assert answer["plans"][0]["renews"] == "2026-11-01"


@pytest.mark.parametrize("failing", ["summary", "copilot_premium_requests"])
def test_github_failing_raises_so_the_provider_writes_nothing(failing):
    with (
        patch("countdown_providers.developer.github.summary", return_value=SUMMARY),
        patch("countdown_providers.developer.github.copilot_premium_requests", return_value=212),
        patch(f"countdown_providers.developer.github.{failing}", side_effect=requests.HTTPError("401 Unauthorized")),
        pytest.raises(requests.RequestException),
    ):
        developer.snapshot("github_pat_abc", TODAY)


def test_copilot_premium_requests_closes_its_session():
    with (
        patch("requests.Session.get", return_value=_response({"usageItems": []})),
        patch("requests.Session.close") as close,
    ):
        github.copilot_premium_requests("github_pat_abc", "nvorkinn")

    close.assert_called_once()


def test_a_workflow_file_that_cant_be_read_is_logged_without_the_repos_name(caplog):
    run = {"path": ".github/workflows/release.yml", "head_sha": "abc"}

    with patch("requests.Session.get", return_value=_response({}, 404)), caplog.at_level(logging.WARNING):
        assert github._workflow_jobs(github.Api("github_pat_abc"), REPOS[0], run) == []

    assert REPOS[0]["full_name"] not in caplog.text


def test_a_matrix_too_large_for_github_has_no_size():
    """GitHub runs at most 256 jobs a matrix: a file asking for more isn't expanded."""
    matrix = {f"axis{n}": list(range(10)) for n in range(3)}

    assert workflow_graph._combinations(matrix) is None
    assert workflow_graph._combinations({"a": list(range(16)), "b": list(range(16))}) is not None
