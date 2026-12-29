"""dev/smoke_cluster.py starts what the manifests say, and notices when it doesn't work."""

import copy

import pytest
import smoke_cluster

SECRETS = {"redis": {"REDIS_PASSWORD": "ci"}, "internal": {"INTERNAL_API_TOKEN": ""}}
# The ServiceAccount token a provider shows Pocket ID, as cluster mounts it.
TOKEN = {
    "serviceAccountToken": {"audience": "https://id.countdown.build", "expirationSeconds": 3600, "path": "pocket-id"}
}
TOKEN_MOUNT = {"name": "pocket-id-token", "mountPath": "/var/run/secrets/tokens", "readOnly": True}


def workload(kind="Deployment", name="provider-weather", **spec):
    container = {
        "name": "countdown",
        "image": "ghcr.io/nvor-labs/countdown-providers:v1.2.3",
        "command": [f"countdown-{name}"],
        "env": [
            {"name": "REDIS_URL", "value": "redis://redis:6379/0"},
            {"name": "REDIS_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "redis", "key": "REDIS_PASSWORD"}}},
        ],
        "resources": {"limits": {"memory": "256Mi"}},
        "securityContext": copy.deepcopy(smoke_cluster.LOCKDOWN),
        "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"}],  # noqa: S108 -- a mount in a manifest
    }
    pod = {"containers": [container], "volumes": [{"name": "tmp", "emptyDir": {"medium": "Memory"}}]}
    return {"kind": kind, "metadata": {"name": name}, "spec": {"template": {"spec": pod}, **spec}}


def run(manifest, pod="pod"):
    return smoke_cluster.run_args(manifest, pod, "countdown-providers:ci", SECRETS)


def test_a_pod_runs_as_its_manifest_says_on_the_local_image():
    assert run(workload(), "provider-weather") == [
        "--name=provider-weather",
        "--hostname=provider-weather",
        "--restart=unless-stopped",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--memory=256m",
        "--tmpfs=/tmp",
        "--env=REDIS_URL=redis://redis:6379/0",
        "--env=REDIS_PASSWORD=ci",
        "--entrypoint=countdown-provider-weather",
        "countdown-providers:ci",
    ]


def test_a_pods_own_settings_are_carried_over():
    manifest = workload()
    spec = smoke_cluster.pod_spec(manifest)
    spec |= {"hostname": "countdown-providers", "terminationGracePeriodSeconds": 60}
    [container] = spec["containers"]
    container |= {"command": ["python", "-m"], "args": ["module"], "envFrom": [{"secretRef": {"name": "internal"}}]}
    container["env"].append({"name": "WORKER_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}})
    args = run(manifest, "render-worker-1")
    assert {
        "--hostname=countdown-providers",
        "--stop-timeout=60",
        "--env=INTERNAL_API_TOKEN=",
        "--env=WORKER_NAME=render-worker-1",
        "--entrypoint=python",
    } <= set(args)
    assert args[-3:] == ["countdown-providers:ci", "-m", "module"]


def test_a_token_for_pocket_id_gets_its_folder_read_only_and_empty_and_its_settings_as_they_are():
    manifest = workload(name="provider-glow")
    spec = smoke_cluster.pod_spec(manifest)
    spec["serviceAccountName"] = "provider-glow"
    spec["volumes"].append({"name": "pocket-id-token", "projected": {"sources": [TOKEN]}})
    [container] = spec["containers"]
    container["volumeMounts"].append(TOKEN_MOUNT)
    container["env"].append({"name": "OAUTH_SA_TOKEN_PATH", "value": "/var/run/secrets/tokens/pocket-id"})
    args = run(manifest)
    assert [arg for arg in args if arg.startswith("--tmpfs=")] == ["--tmpfs=/tmp", "--tmpfs=/var/run/secrets/tokens:ro"]
    assert "--env=OAUTH_SA_TOKEN_PATH=/var/run/secrets/tokens/pocket-id" in args


@pytest.mark.parametrize("sources", [[], [{"secret": {"name": "internal"}}], [TOKEN, {"secret": {"name": "internal"}}]])
def test_a_projected_volume_with_anything_but_one_service_account_token_is_an_error(sources):
    manifest = workload()
    spec = smoke_cluster.pod_spec(manifest)
    spec["volumes"].append({"name": "pocket-id-token", "projected": {"sources": sources}})
    spec["containers"][0]["volumeMounts"].append(TOKEN_MOUNT)
    with pytest.raises(ValueError, match=r"^pod: can't give it the volume "):
        run(manifest)


@pytest.mark.parametrize(
    "change",
    [
        {"securityContext": smoke_cluster.LOCKDOWN | {"readOnlyRootFilesystem": False}},
        {"securityContext": None},
        {"env": [{"name": "HOST", "valueFrom": {"fieldRef": {"fieldPath": "spec.nodeName"}}}]},
        {"volumeMounts": [{"name": "data", "mountPath": "/data"}]},
    ],
)
def test_what_it_cant_reproduce_is_an_error(change):
    manifest = workload()
    spec = smoke_cluster.pod_spec(manifest)
    spec["volumes"].append({"name": "data", "hostPath": {"path": "/data"}})
    spec["containers"][0] |= change
    with pytest.raises(ValueError, match=r"^pod: "):
        run(manifest)


def test_a_statefulsets_pods_are_numbered_and_a_deployment_has_one():
    assert smoke_cluster.pods(workload("StatefulSet", "worker", replicas=2, ordinals={"start": 1})) == [
        "worker-1",
        "worker-2",
    ]
    assert smoke_cluster.pods(workload("StatefulSet", "worker", replicas=1)) == ["worker-0"]
    assert smoke_cluster.pods(workload(replicas=2)) == ["provider-weather"]


def test_workloads_are_found_by_their_image_alone():
    bikes = workload(name="provider-bikes")
    smoke_cluster.pod_spec(bikes)["containers"][0]["image"] = "ghcr.io/nvor-labs/countdown-providers-bikes:v1"
    service = {"kind": "Service", "metadata": {"name": "redis"}}
    assert smoke_cluster.running_on("countdown-providers", [service, bikes, workload()]) == [workload()]


def test_an_undeployed_provider_runs_as_the_weathers_does():
    weather = workload()
    new = smoke_cluster.undeployed("countdown-provider-new", [weather])
    assert smoke_cluster.pods(new) == ["provider-new"]
    assert run(new) == [arg.replace("weather", "new") for arg in run(weather)]
    assert weather == workload()


class Docker:
    """Stands in for docker: every container is up, logs its start and exits with 0, but for what a test changes."""

    def __init__(self):
        self.calls = []
        self.logged = {}
        self.state = {}
        self.exit_code = {}

    def docker(self, *args):
        self.calls.append(args)
        if args[0] != "inspect":
            return ""
        _, _, template, pod = args
        return self.exit_code.get(pod, "0") if "ExitCode" in template else self.state.get(pod, "true 0")

    def logs(self, pod):
        return self.logged.get(pod, "Starting the provider\n")


@pytest.fixture
def docker(monkeypatch):
    fake = Docker()
    secrets = [
        {"kind": "ExternalSecret", "metadata": {"name": name}, "spec": {"data": [{"secretKey": key} for key in keys]}}
        for name, keys in SECRETS.items()
    ]
    manifests = [*secrets, workload(), workload(name="provider-tfl")]
    monkeypatch.setattr(smoke_cluster, "build", lambda: manifests)
    monkeypatch.setattr(smoke_cluster, "docker", fake.docker)
    monkeypatch.setattr(smoke_cluster, "logs", fake.logs)
    monkeypatch.setattr(smoke_cluster, "output", lambda *args, **kwargs: "")
    monkeypatch.setattr(smoke_cluster.time, "sleep", lambda seconds: None)
    return fake


def test_it_passes_when_every_container_starts_keeps_going_and_stops(docker):
    assert smoke_cluster.main("countdown-providers") == 0
    started = [call for call in docker.calls if call[0] == "run"]
    assert len(started) == 2
    assert all({"--pull=never", "--network=countdown-smoke"} <= set(call) for call in started)
    assert ("network", "create", "--internal", "countdown-smoke") in docker.calls
    assert ("stop", "provider-weather", "provider-tfl") in docker.calls


@pytest.mark.parametrize(
    ("broken", "problem"),
    [
        ({"logged": "No module named x"}, "provider-tfl didn't start its loop: No module named x"),
        ({"logged": ""}, "provider-tfl didn't start its loop: it logged nothing"),
        ({"state": "true 1"}, "provider-tfl stopped by itself"),
        ({"state": "false 0"}, "provider-tfl stopped by itself"),
        ({"exit_code": "137"}, "provider-tfl exited with 137, not 0"),
    ],
)
def test_it_fails_when_one_container_doesnt(docker, capsys, broken, problem):
    for what, value in broken.items():
        getattr(docker, what)["provider-tfl"] = value
    assert smoke_cluster.main("countdown-providers") == 1
    assert [line for line in capsys.readouterr().out.splitlines() if line.startswith("::error::")] == [
        f"::error::{problem}"
    ]


@pytest.mark.parametrize(
    ("answers", "problems"),
    [
        ({"HEXISTS": "1", "EXISTS": "0"}, []),
        ({"HEXISTS": "0", "EXISTS": "0"}, ["the render pool didn't draw the pooled screen"]),
        ({"HEXISTS": "1", "EXISTS": "1"}, ["the render pool drew a screen that isn't in it"]),
    ],
)
def test_the_render_pool_draws_its_screen_and_no_other(docker, monkeypatch, answers, problems):
    monkeypatch.setattr(smoke_cluster, "redis", lambda command, *args: answers.get(command, ""))
    assert smoke_cluster.drawing_problems() == problems
